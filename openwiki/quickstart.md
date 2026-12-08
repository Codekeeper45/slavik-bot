---
type: "Навигатор"
title: "Быстрый старт и карта документации Slavik Bot"
description: "Входная навигационная карта живой энциклопедии Slavik Bot v12.0 для владельца Owner и ИИ-агентов: все 5 уровней документации (14 страниц), 54 инструмента + toster_archive, видео-режиссёр GPT 6.2 Sol и архивные мешапы v12.0, виджет провайдеров и лимитов CliProxy, 252 кейса Shadow Bench, 71 тестовый файл и Конституция AGENTS.md."
tags:
  - quickstart
  - navigation
  - overview
  - openwiki
verified:
  - by: openwiki/0.9.0
    at: 2026-12-08T09:51:05.742Z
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
generated: { by: "antigravity", at: "2026-12-08T09:51:05.742Z" }
---

# Быстрый старт и карта документации Slavik Bot

> **Для Owner:** эта база знаний собрана и поддерживается штатным движком **OpenWiki** поверх актуального исходного кода `slavik_bot` (`v12.0`). Она построена **сверху вниз — от смысла продукта к таблицам, эндпоинтам и рискам**, чтобы ты мог быстро восстановить картину системы и безопасно контролировать изменения ИИ-агентов.

---

## Как запускается и живёт процесс (`slavik_bot/main.py`)

Весь Slavik Bot (юзербот Telegram, Память 3.0, `StreamMoments`, `media_outbox`, веб-панель и фоновое обслуживание) работает в **одном `asyncio`-процессе**:

```mermaid
flowchart LR
    START["python -m slavik_bot.main"] --> TEL["init_telemetry() (gzip JSONL + ring)"]
    TEL --> DB["Database.connect() (WAL + 73 MIGRATIONS)"]
    DB --> LLM["LLMClient(settings) (httpx pool + TTS/STT)"]
    LLM --> BOT["SlavikUserbot.start() (Telethon + MemoryEngine + WarmPool + Outbox + StreamMoments)"]
    BOT --> WEB["FastAPI + Uvicorn _Server (WEB_HOST:WEB_PORT)"]
    BOT --> MAINT["maintenance_loop (снапшоты chat_id=None, 15м сжатие, 1ч prune + 24ч shadow GC)"]
    WEB -->|"SIGTERM / Ctrl+C"| STOP["Корректное завершение: maint → bot.stop → llm.close → db.close"]
```

---

## Иерархия документации: 5 уровней погружения (14 страниц)

### Уровень 1. Понимание продукта
- [Продукт Slavik Bot: назначение, возможности и сценарии](./product/overview-and-scenarios.md) — что делает Славик и Slavik Control Panel v12.0, 54 инструмента + `toster_archive`, видеомонтаж и мешапы, 6 чат-игр («Башня»), виджет провайдеров и живые сценарии глазами участника и Owner.

### Уровень 2. Глобальная архитектура
- [Глобальная архитектура и карта подсистем Slavik Bot](./architecture/system-map.md) — общая карта 9 подсистем, `providers_health.py`, `media_outbox.py`, `TurnAlbum`, `history_sync`, `StreamMoments`, провайдеров и последствий изменений.

### Уровень 3. Внутренние механизмы
1. [Жизненный цикл хода в Telegram, контекст и антибан-доставка](./mechanisms/telegram-turn-lifecycle.md) — последовательный пайплайн `System 1 + Associations → StyleCoach`, умная маршрутизация мешапов (`persona.py`), `PromptAssembler`, тул-луп (`MAX_TURN_WALL_SEC=900s`, `video_director=600s`, `python_repl=420s`), `media_outbox.py`, graceful SIGTERM и исправленный `scripts/restart_guard.py`.
2. [LLM-шлюз, Decision-1, Vision, StyleCoach и голосовой контур](./mechanisms/llm-models-and-voice.md) — маршрутизация OpenCode Go / CliProxy / OpenRouter (`stealth/tinsel-alpha` и `word_times`) / Google GenAI (эскалируемый 429-кулдаун) / Fish Audio (`s3-pro-free`, 20 голосов каста ТостерСкрипт), `providers_health.py` и `StyleCoach`.
3. [Память 3.0, ассоциативный граф и гибридный поиск](./mechanisms/memory-3-and-graph.md) — `MemoryEngine` (System 1 `≤ 50 мс`, граф Eq. 2, локальный dense, бюджет портретов `2 200`, федерация, GDPR `forget_user`), `relationship_events`, ночной сон `dream.py`, `AssociationEngine`, `HybridVectorMemory` и `LivingEngine`.
4. [Инструменты (54), видео-режиссёр (GPT 6.2 Sol), архивные мешапы v12.0 и песочница](./mechanisms/tools-sandbox-and-skills.md) — 54 глобальных тула + `toster_archive`, живые видеофоны TTS (`live_video_clip`), кэш `bad_speakers.json`, 1-листовый авто-QA `verify_mashup_speakers`, быстрые ~15с правки (`mashup_manifest.json` + `load_mashup_clips`), RMS+F0 матчинг `word_splice`, `beat_zoom` в `build_song_mashup`, Kimo MCP, `StreamMoments` и `SandboxWarmPool`.
5. [Чат-игры, ведущий и движок «Башня» (Секты и Фиалки)](./mechanisms/chat-games-and-clocktower.md) — Host Runtime v2 для 6 игр, 30 ролей, тайные ЛС-ночи, синхронизация Telegram-опросов и PNG-стол.
6. [Визуальный контур: RefEngine, арты, TurnAlbum, Visual QA и безопасность медиа](./mechanisms/visual-refs-art-and-safety.md) — `RefEngine 2.0`, `ArtPipeline` (до 12 участников, поздние in-flight правки), `TurnAlbum`, Visual QA (Ст. 6 Конституции), стикерпак и fail-closed `MediaEgressGate`.
7. [Квоты, тарифные планы, управление активностью и защита от флуда](./mechanisms/quotas-and-antiabuse.md) — 5 тарифов (`FREE..MAX`), `skip_cooldown`, `_do_be_quieter`, rate-limit mute-уведомлений и «скорострел».
8. [Наблюдаемость, 6-фазный Waterfall, Экзамен 20/20, Shadow Bench и ИИ-Оценщик](./mechanisms/observability-exams-and-ai-reviewer.md) — 6-фазный Waterfall, биллинг `pricing.py` (вкл. `gpt-6.2-sol`), детектор `unbatched_serial_calls`, **20/20** Экзамен, **252-кейсовый** Shadow Bench + `scripts/mashup_bench.py` и ИИ-Экзаменатор.

### Уровень 4. Техническая документация
1. [Веб-панель управления и REST API](./reference/web-panel-and-api.md) — FastAPI, авторизация/CSRF, `/api/*`, 8 роутеров `/api/v2/*` (вкл. `GET /api/v2/providers/health` и `POST /api/v2/providers/cliproxy-password` с маскировкой секретов), виджет «Здоровье провайдеров и лимиты CliProxy», `base.css?v=120` и `DESIGN.md`.
2. [База данных SQLite, миграции, бэкапы и синхронизация истории](./reference/database-and-state.md) — таблицы `SCHEMA_SQL`, `MEMORY3_DDL` и `StreamMoments`, **73** автомиграции `MIGRATIONS`, порядок блокировок `_vec_lock → _write_lock`, `history_sync`, off-loop бэкапы `export_chat_context` (`0600`) и дисковые состояния (`outbox/`, `bad_speakers.json`, `mashup_manifest.json`).
3. [Конфигурация, деплой, CLI-утилиты и тестовая база](./reference/config-deployment-and-tests.md) — `Settings` (вкл. `CLIPROXY_MANAGEMENT_PASSWORD`), Конституция 10 статей + 6 правил регламента (`AGENTS.md`), `scripts/restart_guard.py`, `scripts/build_sandbox.sh`, **71 тестовый файл** (`457+` тестов) и словарь терминов.

### Уровень 5. Управление проектом
- [Технический долг, архитектурные риски и дорожная карта](./governance/tech-debt-risks-and-roadmap.md) — аудит 7 оставшихся монолитов (`arch score 11.6/15`), закрытые в `v10.3–v12.0` риски, матрица blast radius и приоритеты развития.

---

## Быстрые маршруты: с чего начать под конкретную задачу

| Что ты хочешь сделать или понять | Открой сначала | Главная зона риска |
| :--- | :--- | :--- |
| Подкрутить режим чата, лимиты, тарифы или дизайн панели | [Веб-панель и API](./reference/web-panel-and-api.md) + [Квоты](./mechanisms/quotas-and-antiabuse.md) | Новое поле чата прописывать в 4 местах (`SCHEMA_SQL`, `MIGRATIONS`, `update_chat.allowed`, `ChatUpdateReq`). |
| Понять, почему Славик странно ответил или сжёг токены | [Наблюдаемость и Shadow Bench](./mechanisms/observability-exams-and-ai-reviewer.md) + [Жизненный цикл хода](./mechanisms/telegram-turn-lifecycle.md) | Не ломай раскладку префикса `PromptAssembler` (KV-кэш) и source-контракт `_generate_and_send_reply`. |
| Изменить модель, провайдера, `StyleCoach`, промпт или голос | [LLM-шлюз, StyleCoach и голос](./mechanisms/llm-models-and-voice.md) | Не меняй модель эмбеддингов без переиндексации `vec_index`; держи `static_sys ≤ 18 500` и `TOOL_SCHEMAS < 31 500`. |
| Разобраться с памятью, портретами, графом или историей | [Память 3.0 и граф](./mechanisms/memory-3-and-graph.md) + [База данных и history_sync](./reference/database-and-state.md) | Соблюдай порядок `_vec_lock → _write_lock` и GDPR-очистку в `forget_user()`. |
| Поправить арты, `TurnAlbum`, референсы или стикеры | [Визуальный контур](./mechanisms/visual-refs-art-and-safety.md) | По Ст. 6 генерация фото опирается на фильтр самой модели; не ослабляй fail-closed `MediaEgressGate` на веб/песочнице. |
| Добавить инструмент, скилл или правку в `StreamMoments`/Docker | [Агентные инструменты (52) и песочница](./mechanisms/tools-sandbox-and-skills.md) + [Конфиг и тесты](./reference/config-deployment-and-tests.md) | Внешние URL — строго через `netguard`; обнови `benchmarks/cases/` под 100% покрытие и прогони `test_h1_static_ast_signatures`. |
| Запланировать рефакторинг или чистку техдолга | [Техдолг, риски и дорожная карта](./governance/tech-debt-risks-and-roadmap.md) | Перед рестартом на Kubik проверяй активные ходы, арты, песочницу и `StreamMoments` (Регламент #4). |

---

## Как пользоваться и обновлять эту Wiki (памятка OpenWiki)

- **Интерактивный граф в браузере:** `openwiki visualize openwiki --port 4321` (`http://127.0.0.1:4321`).
- **Поиск для ИИ-агентов:** перед крупными правками агент вызывает `openwiki_search` и `openwiki_read`.
- **Штатное обновление после изменений кода:** только через официальный цикл OpenWiki (`openwiki_begin(mode="update", language="ru")` → `openwiki_submit_plan` → `openwiki_next_page` → `openwiki_submit_page` → `openwiki_finish`).

---

## Подтверждённые факты и рекомендации

- **Подтверждённый факт:** `slavik_bot/main.py` поднимает телеметрию, SQLite (73 миграции), `LLMClient`, `SlavikUserbot` (вкл. `SandboxWarmPool`, `media_outbox`, `StreamMoments`), FastAPI/Uvicorn (`_Server` с перехватом SIGTERM) и `maintenance_loop` в одном процессе, а при остановке последовательно завершает `maintenance_loop`, `bot.stop()`, `llm.close()` и `db.close()`.
- **Конституция и сборка:** 10 статей Конституции (свободный обучаемый агент, 4 законных рычага, запрет хардкода/искусственных ограничений, речевая ДНК) и 6 правил операционного регламента (вкл. проверку `scripts/restart_guard.py` перед рестартом на Kubik) закреплены в `AGENTS.md#L18-L41`, а сборка Docker-образа песочницы `slavik-sandbox:v5` вынесена в `scripts/build_sandbox.sh`.
- **Рекомендация:** после значимых правок прогоняй полный `pytest -q tests/` (`71` файл, `457+` тестов), `test_h1_static_ast_signatures`, детерминированный «Экзамен Славика» (20/20) и обновляй затронутые страницы OpenWiki.
