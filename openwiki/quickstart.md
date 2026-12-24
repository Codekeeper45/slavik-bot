---
type: "Навигатор"
title: "Быстрый старт и карта документации Slavik Bot"
description: "Входная навигационная карта живой энциклопедии Slavik Bot для владельца Embro и ИИ-агентов: все 5 уровней документации (14 страниц), дуэт GPT ↔ GLM (@HuntYourMind+), DeepSeek browser_agent поверх Camofox, бесплатный веб-поиск, 54 инструмента + toster_archive, 35 глобальные настройки веб-панели, 83 миграции SQLite, 258 кейсов Shadow Bench, 100 тестовых файлов и Конституция AGENTS.md."
tags:
  - quickstart
  - navigation
  - overview
  - openwiki
verified:
  - by: openwiki/0.9.0
    at: 2026-12-24T08:51:57.445Z
sources:
  - id: openwiki-source-cc7d591773d1b2af9ca25944
    resource: repo://scripts/run_ablation_exam.py
  - id: openwiki-source-2cc2d0c7e0978fbfc81bad3a
    resource: repo://slavik_bot/db.py
  - id: openwiki-source-9ca2e5239d29a1df97a4f3bc
    resource: repo://slavik_bot/main.py
  - id: openwiki-source-aeb163aedc3d672259fcb117
    resource: repo://slavik_bot/shadow_bench/v35.py
  - id: openwiki-source-d13c129048288b0b1d570c33
    resource: repo://slavik_bot/web_panel.py
generated: { by: "codex", at: "2026-12-24T08:51:57.445Z" }
---

# Быстрый старт и карта документации Slavik Bot

Для проверки v35 откройте [панель](./reference/web-panel-and-api.md) и [описание экзамена](./mechanisms/observability-exams-and-ai-reviewer.md). По умолчанию действует off. Для сравнения доступны coach и hybrid. Проверяйте голоса в отдельном каталоге до включения в рабочих чатах.

Для разбора v34.4 начните с [подготовки хода](./mechanisms/telegram-turn-lifecycle.md), [памяти](./mechanisms/memory-3-and-graph.md) и [условий теневого сравнения](./mechanisms/observability-exams-and-ai-reviewer.md). При сравнении ревизий храните результаты и срез каждой ревизии раздельно.


> **Для Embro:** эта база знаний собрана и поддерживается штатным движком **OpenWiki** поверх актуального исходного кода `slavik_bot`. Она построена **сверху вниз — от смысла продукта к таблицам, эндпоинтам и рискам**, чтобы ты мог быстро восстановить картину системы и безопасно контролировать изменения ИИ-агентов.

---

## Как запускается и живёт процесс (`slavik_bot/main.py`)

Весь Slavik Bot (юзербот Telegram, дуэт GPT ↔ GLM, Память 3.0, `StreamMoments`, `media_outbox`, автономный браузер-субагент, веб-панель и фоновое обслуживание) работает в **одном `asyncio`-процессе**:

```mermaid
flowchart LR
    START["python -m slavik_bot.main"] --> TEL["init_telemetry() (gzip JSONL + ring)"]
    TEL --> DB["Database.connect() (WAL + 83 MIGRATIONS)"]
    DB --> LLM["LLMClient(settings) (httpx pool + TTS/STT + Embedding 2)"]
    LLM --> BOT["SlavikUserbot.start() (Telethon + MemoryEngine + WarmPool + Outbox + StreamMoments)"]
    BOT --> WEB["FastAPI + Uvicorn _Server (WEB_HOST:WEB_PORT)"]
    BOT --> MAINT["maintenance_loop (снапшоты chat_id=None, 15м сжатие, 1ч prune + 24ч shadow GC)"]
    WEB -->|"SIGTERM / Ctrl+C"| STOP["Корректное завершение: maint → bot.stop → llm.close → db.close"]
```

---

## Иерархия документации: 5 уровней погружения (14 страниц)

### Уровень 1. Понимание продукта
- [Продукт Slavik Bot: назначение, возможности и сценарии](./product/overview-and-scenarios.md) — что делает Славик и Slavik Control Panel, дуэт GPT ↔ GLM (`@HuntYourMind+`), 54 инструмента + `toster_archive`, бесплатный веб-поиск, автономный браузер-субагент DeepSeek + Camofox, видеомонтаж/мешапы, 6 чат-игр («Башня») и живые сценарии глазами участника и Embro.

### Уровень 2. Глобальная архитектура
- [Глобальная архитектура и карта подсистем Slavik Bot](./architecture/system-map.md) — общая карта 9 подсистем, `providers_health.py`, `media_outbox.py`, `TurnAlbum`, `history_sync`, `StreamMoments`, `free_web_search.py`, `browser_agent.py`, провайдеров и последствий изменений.

### Уровень 3. Внутренние механизмы
1. [Жизненный цикл хода в Telegram, контекст и антибан-доставка](./mechanisms/telegram-turn-lifecycle.md) — двухфазный дуэт GPT ↔ GLM (пре-режиссура + пост-тул шлифовка после тулов + `ask_style_coach`), оптимизированный `dyn_ctx` и `PromptAssembler`, тул-луп (`MAX_TURN_WALL_SEC=900s`, `video_director=600s`, `python_repl=420s`), `media_outbox.py`, graceful SIGTERM и `scripts/restart_guard.py`.
2. [LLM-шлюз, Decision-1, Vision, StyleCoach и голосовой контур](./mechanisms/llm-models-and-voice.md) — маршрутизация OpenCode Go / CliProxy / OpenRouter (`meta/muse-ember-1.1:free`, `stealth/tinsel-alpha`, `word_times`) / Google GenAI (эскалируемый 429-кулдаун + кэш-экономный Gemini Embedding 2) / Fish Audio (`s3-pro-free`, 20 голосов каста ТостерСкрипт), `providers_health.py` и дуэт `StyleCoach` (`glm-5.3-flash` / `glm-5.4`).
3. [Память 3.0, ассоциативный граф и гибридный поиск](./mechanisms/memory-3-and-graph.md) — `MemoryEngine` (System 1 `≤ 50 мс`, граф Eq. 2, локальный dense, дедуп-кэш Gemini Embedding 2, бюджет портретов `2 200`, федерация, GDPR `forget_user`), `relationship_events`, ночной сон `dream.py`, `AssociationEngine`, `HybridVectorMemory` и `LivingEngine`.
4. [Инструменты (54), видео-режиссёр (GPT 6.2 Sol), бесплатный веб-поиск, DeepSeek browser_agent и песочница](./mechanisms/tools-sandbox-and-skills.md) — 54 глобальных тула + `toster_archive` в 23 модулях `tool_domains/`, бесплатный `free_web_search.py`, `browser` v2 + автономный субагент `browser_agent` на DeepSeek поверх Camofox, архивные мешапы (`live_video_clip`, `bad_speakers.json`, `verify_mashup_speakers`, `mashup_manifest.json`), Kimo MCP, `StreamMoments` и `SandboxWarmPool`.
5. [Чат-игры, ведущий и движок «Башня» (Секты и Фиалки)](./mechanisms/chat-games-and-clocktower.md) — Host Runtime v2 для 6 игр, 30 ролей, тайные ЛС-ночи, синхронизация Telegram-опросов и PNG-стол.
6. [Визуальный контур: RefEngine, арты, TurnAlbum, Visual QA и безопасность медиа](./mechanisms/visual-refs-art-and-safety.md) — `RefEngine 2.0`, усиленный `ArtPipeline` (`gpt-image-2.6`, слот-лок персонажей, анатомия рук и ролей, до 12 участников, поздние in-flight правки), `TurnAlbum`, Visual QA (Ст. 6 Конституции), стикерпак и fail-closed `MediaEgressGate`.
7. [Квоты, тарифные планы, управление активностью и защита от флуда](./mechanisms/quotas-and-antiabuse.md) — 5 тарифов (`FREE..MAX`), `skip_cooldown`, `_do_be_quieter`, rate-limit mute-уведомлений и «скорострел».
8. [Наблюдаемость, 6-фазный Waterfall, Экзамен 20/20, Shadow Bench и ИИ-Оценщик](./mechanisms/observability-exams-and-ai-reviewer.md) — 6-фазный Waterfall, биллинг `pricing.py` (вкл. `gpt-6.2-sol`), детектор `unbatched_serial_calls`, **20/20** Экзамен, **258-кейсовый** Shadow Bench + `scripts/mashup_bench.py`, слепой голосовой экзамен `scripts/voice_exam.py` и ИИ-Экзаменатор.

### Уровень 4. Техническая документация
1. [Веб-панель управления и REST API](./reference/web-panel-and-api.md) — FastAPI, авторизация/CSRF, `/api/*` (100% паритет всех **35 глобальных настроек** между `web_panel.py` и `web_ui.html`, плитка `Браузер / DeepSeek`, `muse-ember` в `VISION_MODEL_RE`), 8 роутеров `/api/v2/*` (вкл. `GET /api/v2/providers/health` и `POST /api/v2/providers/cliproxy-password` с маскировкой секретов), виджет провайдеров и `DESIGN.md`.
2. [База данных SQLite, миграции, бэкапы и синхронизация истории](./reference/database-and-state.md) — таблицы `SCHEMA_SQL`, `MEMORY3_DDL` и `StreamMoments`, **83** автомиграции `MIGRATIONS`, порядок блокировок `_vec_lock → _write_lock`, `history_sync`, off-loop бэкапы `export_chat_context` (`0600`) и дисковые состояния (`outbox/`, `bad_speakers.json`, `mashup_manifest.json`).
3. [Конфигурация, деплой, CLI-утилиты и тестовая база](./reference/config-deployment-and-tests.md) — `Settings` (вкл. `CLIPROXY_MANAGEMENT_PASSWORD`, `SLAVIK_BROWSER_URL`, `DEFAULT_VIDEO_MODEL`, `CUSTOM_LLM_*`), Конституция 10 статей + 6 правил регламента (`AGENTS.md`), `scripts/restart_guard.py`, `scripts/build_sandbox.sh`, **100 тестовых файлов** (`700+` тестов) и словарь терминов.

### Уровень 5. Управление проектом
- [Технический долг, архитектурные риски и дорожная карта](./governance/tech-debt-risks-and-roadmap.md) — аудит 7 оставшихся монолитов (`arch score 11.3/15`, `tools.py` вынесен до `1 886` строк), закрытые риски, матрица blast radius и приоритеты развития.

---

## Быстрые маршруты: с чего начать под конкретную задачу

| Что ты хочешь сделать или понять | Открой сначала | Главная зона риска |
| :--- | :--- | :--- |
| Подкрутить режим чата, лимиты, глобальные модели или дизайн панели | [Веб-панель и API](./reference/web-panel-and-api.md) + [Квоты](./mechanisms/quotas-and-antiabuse.md) | Новое поле чата прописывать в 4 местах (`SCHEMA_SQL`, `MIGRATIONS`, `update_chat.allowed`, `ChatUpdateReq`); глобальную настройку — в `web_panel.py` + `web_ui.html` (`test_web_panel_settings_full_parity_with_ui`). |
| Понять, почему Славик странно ответил или сжёг токены | [Наблюдаемость и Shadow Bench](./mechanisms/observability-exams-and-ai-reviewer.md) + [Жизненный цикл хода](./mechanisms/telegram-turn-lifecycle.md) | Не ломай раскладку префикса `PromptAssembler` (KV-кэш), пост-тул шлифовку дуэта и source-контракт `_generate_and_send_reply`. |
| Изменить модель, провайдера, дуэт `StyleCoach`, промпт или голос | [LLM-шлюз, StyleCoach и голос](./mechanisms/llm-models-and-voice.md) | Не меняй модель эмбеддингов без переиндексации `vec_index`; правку голоса прогоняй через слепой `scripts/voice_exam.py`; держи `static_sys ≤ 18 500` и `TOOL_SCHEMAS < 31 500`. |
| Разобраться с памятью, портретами, графом или историей | [Память 3.0 и граф](./mechanisms/memory-3-and-graph.md) + [База данных и history_sync](./reference/database-and-state.md) | Соблюдай порядок `_vec_lock → _write_lock`, бюджет эмбеддингов и GDPR-очистку в `forget_user()`. |
| Поправить арты, `TurnAlbum`, референсы или стикеры | [Визуальный контур](./mechanisms/visual-refs-art-and-safety.md) | По Ст. 6 генерация фото опирается на фильтр самой модели; сохраняй слот-лок и не ослабляй fail-closed `MediaEgressGate` на веб/песочнице. |
| Добавить инструмент, скилл или правку в `browser_agent`/`free_web_search`/Docker | [Инструменты (54), браузер и песочница](./mechanisms/tools-sandbox-and-skills.md) + [Конфиг и тесты](./reference/config-deployment-and-tests.md) | Внешние URL — строго через `netguard`; `browser_agent` закрывает только собственные вкладки `opened_tabs`; прогоняй `test_h1_static_ast_signatures`. |
| Запланировать рефакторинг или чистку техдолга | [Техдолг, риски и дорожная карта](./governance/tech-debt-risks-and-roadmap.md) | Перед рестартом на Kubik обязательно запускай `scripts/restart_guard.py` (Регламент #4). |

---

## Как пользоваться и обновлять эту Wiki (памятка OpenWiki)

- **Интерактивный граф в браузере:** `openwiki visualize openwiki --port 4321` (`http://127.0.0.1:4321`).
- **Поиск для ИИ-агентов:** перед крупными правками агент вызывает `openwiki_search` и `openwiki_read`.
- **Штатное обновление после изменений кода:** только через официальный цикл OpenWiki (`openwiki_begin(mode="update", language="ru")` → `openwiki_submit_plan` → `openwiki_next_page` → `openwiki_submit_page` → `openwiki_finish`).

---

## Подтверждённые факты и рекомендации

- **Подтверждённый факт:** `slavik_bot/main.py` поднимает телеметрию, SQLite (**83** миграции), `LLMClient`, `SlavikUserbot` (вкл. `SandboxWarmPool`, `media_outbox`, `StreamMoments`), FastAPI/Uvicorn (`_Server` с перехватом SIGTERM) и `maintenance_loop` в одном процессе, а при остановке последовательно завершает `maintenance_loop`, `bot.stop()`, `llm.close()` и `db.close()`.
- **Конституция и сборка:** 10 статей Конституции (свободный обучаемый агент, 4 законных рычага, запрет хардкода/искусственных ограничений, речевая ДНК) и 6 правил операционного регламента (вкл. слепой голосовой экзамен `scripts/voice_exam.py` и проверку `scripts/restart_guard.py` перед рестартом на Kubik) закреплены в `AGENTS.md#L18-L41`, а сборка Docker-образа песочницы `slavik-sandbox:v5` вынесена в `scripts/build_sandbox.sh`.
- **Рекомендация:** после значимых правок прогоняй `pytest -q tests/` (**100** файлов, `700+` тестов), `test_h1_static_ast_signatures`, `test_web_panel_settings_full_parity_with_ui`, детерминированный «Экзамен Славика» (20/20) и обновляй затронутые страницы OpenWiki.
