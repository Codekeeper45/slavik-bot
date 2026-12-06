---
type: "Навигатор"
title: "Быстрый старт и карта документации Slavik Bot"
description: "Входная навигационная карта живой энциклопедии Slavik Bot v10.7 для владельца Owner и ИИ-агентов: все 5 уровней документации, 52 инструмента + toster_archive, 233 кейса Shadow Bench, расширенная Конституция 10 статей (свободный обучаемый агент, 4 рычага, анти-хардкод) и жизненный цикл процесса."
tags:
  - quickstart
  - navigation
  - overview
  - openwiki
verified:
  - by: openwiki/0.9.0
    at: 2026-12-06T17:51:59.289Z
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
generated: { by: "antigravity", at: "2026-12-06T17:51:59.289Z" }
---

# Быстрый старт и карта документации Slavik Bot

> **Для Owner:** эта база знаний собрана и поддерживается штатным движком **OpenWiki** поверх актуального исходного кода `slavik_bot` (`v10.7`). Она построена **сверху вниз — от смысла продукта к таблицам, эндпоинтам и рискам**, чтобы ты мог быстро восстановить картину системы и безопасно контролировать изменения ИИ-агентов.

---

## Как запускается и живёт процесс (`slavik_bot/main.py`)

Весь Slavik Bot (юзербот Telegram, Память 3.0, `StreamMoments`, веб-панель и фоновое обслуживание) работает в **одном `asyncio`-процессе**:

```mermaid
flowchart LR
    START["python -m slavik_bot.main"] --> TEL["init_telemetry() (gzip JSONL + ring)"]
    TEL --> DB["Database.connect() (WAL + 71 MIGRATIONS)"]
    DB --> LLM["LLMClient(settings) (httpx pool + TTS/STT)"]
    LLM --> BOT["SlavikUserbot.start() (Telethon + MemoryEngine + WarmPool + StreamMoments)"]
    BOT --> WEB["FastAPI + Uvicorn (WEB_HOST:WEB_PORT)"]
    BOT --> MAINT["maintenance_loop (снапшоты chat_id=None, 15м сжатие, 1ч prune + 24ч shadow GC)"]
    WEB -->|"SIGTERM / Ctrl+C"| STOP["Корректное завершение: maint → bot.stop → llm.close → db.close"]
```

---

## Иерархия документации: 5 уровней погружения

### Уровень 1. Понимание продукта
- [Продукт Slavik Bot: назначение, возможности и сценарии](./product/overview-and-scenarios.md) — что делает Славик и Slavik Control Panel, 52 инструмента (вкл. `chat_info` и `StreamMoments`), защищённый `/славик сброс` и живые сценарии глазами участника и Owner.

### Уровень 2. Глобальная архитектура
- [Глобальная архитектура и карта подсистем Slavik Bot](./architecture/system-map.md) — общая карта 9 подсистем, `TurnAlbum`, `history_sync`, `StreamMoments`, провайдеров, хранилищ и последствий изменений.

### Уровень 3. Внутренние механизмы
1. [Жизненный цикл хода в Telegram, контекст и антибан-доставка](./mechanisms/telegram-turn-lifecycle.md) — последовательный пайплайн `System 1 + Associations → StyleCoach`, допуск выразительных тулов в `_context_ai_check_missing`, полноценный агентный ход `_run_proactive_agenda_turn` в `_agenda_ticker`, `PromptAssembler`, тул-луп без урезания бюджетов и нативные `tg://user?id=` упоминания в `burst_sender.py`.
2. [LLM-шлюз, Decision-1, Vision, StyleCoach и голосовой контур](./mechanisms/llm-models-and-voice.md) — маршрутизация OpenCode Go / CliProxy / Google GenAI / Fish Audio (`s2.1-pro-free`), контекстно-оснащённый 6-регистровый `StyleCoach` (байки, чёрный юмор, спонтанные стикеры/мемы/арт/код), `gemini-decision-1`, `check_image_safety`, STT/TTS и бюджеты `persona.py`.
3. [Память 3.0, ассоциативный граф и гибридный поиск](./mechanisms/memory-3-and-graph.md) — `MemoryEngine` (System 1 `≤ 50 мс` с включёнными по умолчанию графом Eq. 2 и локальным dense со stale-while-revalidate, бюджет портретов `2 200`, федерация, GDPR `forget_user`), 5 фаз живой памяти персонажа, бэкфилл `relationship_events`, `AssociationEngine` (dense + 2-хоп + `toster_archive`), `HybridVectorMemory` и `LivingEngine` с `creative_itch`.
4. [Агентные инструменты (52), батчинг, StreamMoments и песочница](./mechanisms/tools-sandbox-and-skills.md) — **52** компактных инструмента в `tool_domains/*` (вкл. zero-Docker `chat_info`, `style_consult`, `telegram_poll`, `chat_sql`, `live_quote`), защищённый `StreamMoments`, `send_album` через `MediaEgressGate`, `SandboxWarmPool` и 20 навыков `skills/`.
5. [Визуальный контур: RefEngine, арты, TurnAlbum, Visual QA и безопасность медиа](./mechanisms/visual-refs-art-and-safety.md) — `RefEngine 2.0`, `ArtPipeline` с честным `no_refs=True`, `TurnAlbum` (единый альбом до 6 артов за ход), Visual QA без локальной NSFW-цензуры (Ст. 6 Конституции), официальный стикерпак и fail-closed `MediaEgressGate`.
6. [Квоты, тарифные планы, управление активностью и защита от флуда](./mechanisms/quotas-and-antiabuse.md) — 5 тарифов (`FREE..MAX`), `skip_cooldown` для мульти-арт батча в одном ходе, `_do_be_quieter` для админов без правки `spontaneous_chance`, rate-limit mute-уведомлений и «скорострел».
7. [Наблюдаемость, 6-фазный Waterfall, Экзамен 20/20, Shadow Bench (229) и ИИ-Оценщик](./mechanisms/observability-exams-and-ai-reviewer.md) — 6-фазный Waterfall, биллинг ₽/$, детектор `unbatched_serial_calls`, **20/20** детерминированный Экзамен, **229-кейсовый** Shadow Bench со 100% покрытием 52 тулов и ИИ-Экзаменатор.

### Уровень 4. Техническая документация
1. [Веб-панель управления и REST API](./reference/web-panel-and-api.md) — FastAPI, авторизация/CSRF, `/api/*` (автобэкап `/reset`, `/sync_history`, `heal_recent_history` при включении чата) и 6 роутеров `/api/v2/*`, zero-bundler фронтенд и дизайн-система `DESIGN.md`.
2. [База данных SQLite, миграции, бэкапы и синхронизация истории](./reference/database-and-state.md) — таблицы `SCHEMA_SQL`, `MEMORY3_DDL` и `StreamMoments`, **71** автомиграция `MIGRATIONS` (вкл. `chats.dream_enabled`), `relationship_events` и `dream_logs`, порядок блокировок `_vec_lock → _write_lock`, пакетный `history_sync` и приватные off-loop бэкапы `export_chat_context` (`0600`).
3. [Конфигурация, деплой, CLI-утилиты и тестовая база](./reference/config-deployment-and-tests.md) — `Settings` (без секретов), расширенная Конституция 10 статей (свободный обучаемый агент, 4 рычага, анти-хардкод) + 6 правил регламента в `AGENTS.md`, карта файлов, `scripts/build_sandbox.sh`, **56 тестовых файлов** (278 офлайн-тестов, AST-страж по 20 атрибутам) и словарь терминов.

### Уровень 5. Управление проектом
- [Технический долг, архитектурные риски и дорожная карта](./governance/tech-debt-risks-and-roadmap.md) — аудит 7 оставшихся монолитов (`arch score 11.3/15`), закрытые в `v10.3` критические риски, матрица blast radius и приоритеты развития.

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

- **Подтверждённый факт:** `slavik_bot/main.py` поднимает телеметрию, SQLite (71 миграция), `LLMClient`, `SlavikUserbot`, FastAPI/Uvicorn и `maintenance_loop` (с глобальными снапшотами `chat_id=None` и 24ч GC shadow-веток) в одном процессе, а при остановке последовательно завершает `maintenance_loop`, `bot.stop()` (вкл. `StreamMoments`), `llm.close()` и `db.close()`.
- **Конституция и сборка:** расширенные 10 статей Конституции (свободный обучаемый агент, 4 законных рычага, запрет хардкода/искусственных ограничений, речевая ДНК) и 6 правил операционного регламента закреплены в `AGENTS.md#L18-L41`, а сборка Docker-образа песочницы `slavik-sandbox:v5` вынесена в `scripts/build_sandbox.sh`.
- **Рекомендация:** после значимых правок прогоняй полный `pytest -q tests/` (278 офлайн-тестов), `test_h1_static_ast_signatures`, детерминированный «Экзамен Славика» (20/20) и обновляй затронутые страницы OpenWiki.
