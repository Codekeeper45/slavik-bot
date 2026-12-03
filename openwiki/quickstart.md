---
type: "Навигатор"
title: "Быстрый старт и карта документации Slavik Bot"
description: "Входная навигационная карта живой энциклопедии Slavik Bot для владельца Owner и ИИ-агентов: все 5 уровней документации, быстрые маршруты по задачам, жизненный цикл запуска процесса и памятка по OpenWiki."
tags:
  - quickstart
  - navigation
  - overview
  - openwiki
verified:
  - by: openwiki/0.9.0
    at: 2026-12-03T11:11:35.314Z
sources:
  - id: openwiki-source-8037e2358a2c4f9b2c722a11
    resource: repo://AGENTS.md
  - id: openwiki-source-0612ff143250c43ebbfbb3ba
    resource: repo://PRODUCT.md
  - id: openwiki-source-98102ef5b50e11199f5ff580
    resource: repo://scripts/build_sandbox.sh
  - id: openwiki-source-0d397c96fd7841323d21bfac
    resource: repo://slavik_bot/config.py
  - id: openwiki-source-9ca2e5239d29a1df97a4f3bc
    resource: repo://slavik_bot/main.py
  - id: openwiki-source-d13c129048288b0b1d570c33
    resource: repo://slavik_bot/web_panel.py
generated: { by: "antigravity", at: "2026-12-03T11:11:35.314Z" }
---

# Быстрый старт и карта документации Slavik Bot

> **Для Owner:** эта база знаний собрана и поддерживается штатным движком **OpenWiki** поверх реального исходного кода `slavik_bot`. Она построена **сверху вниз — от смысла продукта к конкретным таблицам, эндпоинтам и рискам**, чтобы ты мог быстро восстановить полную картину системы и безопасно контролировать изменения ИИ-агентов.

---

## Как запускается и живёт процесс (`slavik_bot/main.py`)

Весь Slavik Bot (юзербот Telegram, Память 3.0, веб-панель и фоновое обслуживание) работает в **одном `asyncio`-процессе**:

```mermaid
flowchart LR
    START["python -m slavik_bot.main"] --> TEL["init_telemetry() (gzip JSONL + ring)"]
    TEL --> DB["Database.connect() (WAL + 67 MIGRATIONS)"]
    DB --> LLM["LLMClient(settings) (httpx pool + TTS/STT)"]
    LLM --> BOT["SlavikUserbot.start() (Telethon MTProto + MemoryEngine + Sandbox)"]
    BOT --> WEB["FastAPI + Uvicorn (WEB_HOST:WEB_PORT)"]
    BOT --> MAINT["maintenance_loop (глобальный старт-снапшот chat_id=None, 15 мин сжатие, 1 ч снапшот + prune)"]
    WEB -->|"SIGTERM / Ctrl+C"| STOP["Корректное завершение: maint → bot.stop → llm.close → db.close"]
```

---

## Иерархия документации: 5 уровней погружения

### Уровень 1. Понимание продукта
- [Продукт Slavik Bot: назначение, возможности и сценарии](./product/overview-and-scenarios.md) — что делает Славик и Slavik Control Panel, какие фичи работают на проде vs опциональны, реальные сценарии глазами участника чата и владельца Owner.

### Уровень 2. Глобальная архитектура
- [Глобальная архитектура и карта подсистем](./architecture/system-map.md) — общая карта всех модулей, провайдеров, хранилищ, потоков данных и границ ответственности внутри единого процесса.

### Уровень 3. Внутренние механизмы
1. [Жизненный цикл сообщения и хода агента](./mechanisms/telegram-turn-lifecycle.md) — путь сообщения от Telethon и триггеров (`direct` / `spontaneous` / `Decision-1`) через `PromptAssembler` (KV-кэш), тул-луп с `TurnLedger`, проверку `#msg_id` до `AntiBanSender` и жёстких тестовых контрактов.
2. [LLM-шлюз, Decision-1, Vision и голосовой контур](./mechanisms/llm-models-and-voice.md) — маршрутизация OpenCode Go / CliProxy / Google GenAI / Fish Audio, каскады fallback, `gemini-decision-1`, `check_image_safety`, STT/TTS и 6 персон.
3. [Память 3.0, ассоциативный граф и гибридный поиск](./mechanisms/memory-3-and-graph.md) — `MemoryEngine` (System 1 `<= 50 мс`, System 2, формулы Eq. 1–Eq. 5, федерация, GDPR `forget_user`), реальная роль `MemoryManager`, `HybridVectorMemory` (`gemini-embedding-2`) и `LivingEngine`.
4. [Инструменты агента, Docker-песочница и навыки](./mechanisms/tools-sandbox-and-skills.md) — **45** компактных инструментов `ToolExecutor` (`tool_domains/schemas.py`), локальная аналитика `chat_analytics`, SQLite-first + Delta Backfill, read-only параллелизм, Docker-контейнер `slavik-sandbox:v5` (`scripts/build_sandbox.sh`), Skills Forge, игры, разбор ссылок, Pinterest, видео-мемы и 4-слойный `netguard` (anti-SSRF).
5. [Визуальный контур: RefEngine, арты, стикеры и безопасность медиа](./mechanisms/visual-refs-art-and-safety.md) — пиксельный судья контактных листов `RefEngine 2.0`, защита от `CAPTION_ONLY_TRAP`, `ArtPipeline` + Visual QA + регрессия `#744472`, официальный стикерпак через `@Stickers` и fail-closed `MediaEgressGate` (включая 18+ красные линии и изоляцию `:nsfw=1`).
6. [Квоты, тарифные планы и защита от флуда](./mechanisms/quotas-and-antiabuse.md) — 5 тарифов (`FREE..MAX`), 5-часовое окно, динамическое сжатие под нагрузкой, `strict_hard_limits` (с лимитом `chat_update <= 1`), pre-flight `peek_art_remaining()`, анти-флуд «скорострел», игнор-лист и списание автономных ходов на владельца.
7. [Телеметрия, биллинг моделей, «Экзамен Славика» и ИИ-Оценщик](./mechanisms/observability-exams-and-ai-reviewer.md) — сквозная телеметрия `telemetry_scope`, учёт расходов ₽/$, формула `Slavik Index`, детектор нерациональности с кэш-калибровкой, **16+6** сценариев экзамена и цикл ревью Antigravity.

### Уровень 4. Техническая документация
1. [Веб-панель управления и REST API](./reference/web-panel-and-api.md) — FastAPI, авторизация/CSRF, все эндпоинты `/api/*` и 6 роутеров `/api/v2/*`, модульные ES-файлы `static/panel/*` (`telemetry.js` + `telemetry_charts.js` + `telemetry_reviewer.js`) и дизайн-система `DESIGN.md` с адаптивными токенами `--series-1..8`.
2. [База данных SQLite, миграции и управление состоянием](./reference/database-and-state.md) — 47 таблиц + 3 FTS5-индекса, композитные индексы Памяти 3.0, ER-диаграмма, 67 автомиграций `MIGRATIONS`, порядок блокировок `_vec_lock -> _write_lock` и почасовая очистка `prune_old_records`.
3. [Конфигурация, структура репозитория, тесты и словарь терминов](./reference/config-deployment-and-tests.md) — переменные окружения `Settings` (без секретов), Конституция разработки в `AGENTS.md`, карта файлов, `scripts/build_sandbox.sh`, тесты-стражи (`151` офлайн-тест) и полный словарь терминов проекта.

### Уровень 5. Управление проектом
- [Техдолг, риски и дорожная карта](./governance/tech-debt-risks-and-roadmap.md) — Конституция разработки (6 законов против туннельных костылей), крупнейшие монолиты, журнал закрытых P1 и v9.0 задач, матрица рисков и приоритеты дальнейшего развития.

---

## Быстрые маршруты: с чего начать под конкретную задачу

| Что ты хочешь сделать или понять | Открой сначала | Главная зона риска |
| :--- | :--- | :--- |
| Подкрутить режим чата, лимиты, тарифы или дизайн панели | [Веб-панель и API](./reference/web-panel-and-api.md) + [Квоты](./mechanisms/quotas-and-antiabuse.md) | Новое поле чата нужно прописать в 4 местах (`SCHEMA_SQL`, `MIGRATIONS`, `update_chat.allowed`, `ChatUpdateReq`). |
| Понять, почему Славик странно ответил или сжёг токены | [Телеметрия и ИИ-Оценщик](./mechanisms/observability-exams-and-ai-reviewer.md) + [Жизненный цикл хода](./mechanisms/telegram-turn-lifecycle.md) | Не ломай раскладку префикса в `PromptAssembler` (обвалит KV-кэш) и source-контракт `_generate_and_send_reply`. |
| Изменить модель, провайдера, промпт или голос | [LLM-шлюз и голосовой контур](./mechanisms/llm-models-and-voice.md) | Не меняй модель эмбеддингов без полной переиндексации `vec_index`; обнови тарифы в `pricing.py`. |
| Разобраться с памятью, портретами, графом или федерацией | [Память 3.0 и граф](./mechanisms/memory-3-and-graph.md) + [База данных](./reference/database-and-state.md) | Соблюдай порядок блокировок `_vec_lock -> _write_lock` и GDPR-очистку в `forget_user()`. |
| Поправить арты, референсы, стикеры или NSFW-фильтр | [Визуальный контур](./mechanisms/visual-refs-art-and-safety.md) | Проверяй регрессию `#744472` (`EXPLICIT REFERENCE USAGE DIRECTIVES`) и не ослабляй fail-closed шлюз. |
| Добавить инструмент, скилл или правку в Docker-песочнице | [Инструменты и песочница](./mechanisms/tools-sandbox-and-skills.md) + [Конфиг и тесты](./reference/config-deployment-and-tests.md) | Все внешние URL — строго через `netguard.safe_get()`; прогоняй `test_h1_static_ast_signatures` и `test_v78_perf_and_timeouts.py`. |
| Запланировать рефакторинг или чистку техдолга | [Техдолг, риски и дорожная карта](./governance/tech-debt-risks-and-roadmap.md) | Резать монолиты (`tools.py`, `tg_client.py`, `db.py`) только за фасадом с сохранением всех сигнатур. |

---

## Как пользоваться и обновлять эту Wiki (памятка OpenWiki)

- **Интерактивный граф в браузере:** запусти локально `openwiki visualize openwiki --port 4321` и открой `http://127.0.0.1:4321` — слева граф связей между страницами, справа чтение Markdown и переходы по ссылкам.
- **Поиск для ИИ-агентов:** перед крупными правками агент вызывает MCP-инструменты `openwiki_search` и `openwiki_read`, чтобы не гадать по 52 000 строкам кода.
- **Штатное обновление после изменений кода:** документация обновляется только через официальный цикл OpenWiki (`openwiki_begin(mode="update")` → проверка затронутых страниц и Claims → `openwiki_submit_page` → `openwiki_finish`), регламентированный в `AGENTS.md` и `openwiki/INSTRUCTIONS.md`.

---

## Подтверждённые факты и рекомендации

- **Подтверждённый факт:** `slavik_bot/main.py` поднимает телеметрию, SQLite, `LLMClient`, `SlavikUserbot`, FastAPI/Uvicorn и `maintenance_loop` (с глобальными снапшотами `chat_id=None`) в одном процессе, а при остановке последовательно отменяет `maintenance_loop` и вызывает `bot.stop()`, `llm.close()`, `db.close()`.
- **Конституция и сборка:** правила разработки без туннельных костылей закреплены в `AGENTS.md`, а воспроизводимая сборка Docker-образа песочницы `slavik-sandbox:v5` вынесена в `scripts/build_sandbox.sh`.
- **Рекомендация:** начинай любую новую задачу с этой карты маршрутов и после значимых правок прогоняй `python3 scripts/run_slavik_exam.py --save` (16 детерминированных сценариев) + обновление затронутых страниц OpenWiki.
