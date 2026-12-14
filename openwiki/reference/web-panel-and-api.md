---
type: "Справочник"
title: "Веб-панель управления и REST API"
description: "Уровень 4: архитектура Slavik Control Panel (FastAPI, fail-closed CSRF, 8 модульных роутеров /api/v2, 100% паритет всех 32 глобальных настроек между web_panel.py и web_ui.html, статус Camofox и DeepSeek browser_agent, виджет здоровья провайдеров и DESIGN.md)."
tags:
  - reference
  - web-panel
  - fastapi
  - rest-api
  - security
  - frontend
verified:
  - by: openwiki/0.9.0
    at: 2026-12-14T12:52:29.429Z
sources:
  - id: openwiki-source-ca9eabc24825e6ff0edc2967
    resource: repo://DESIGN.md
  - id: openwiki-source-2eb541d46bb544ba6f513638
    resource: repo://slavik_bot/evolution_scoring.py
  - id: openwiki-source-b0fe2a8a953563513deb7329
    resource: repo://slavik_bot/panel/__init__.py
  - id: openwiki-source-f79f0f8bb17ea00735b070b5
    resource: repo://slavik_bot/panel/deps.py
  - id: openwiki-source-105967c532dc8c51d2b7dd28
    resource: repo://slavik_bot/panel/routers/engine.py
  - id: openwiki-source-9f7ae55b4579d26f012b39a2
    resource: repo://slavik_bot/panel/routers/games_sim.py
  - id: openwiki-source-7e0321704299c0e96fe21cc6
    resource: repo://slavik_bot/panel/routers/games.py
  - id: openwiki-source-86ded913ea398d770e1ad6b0
    resource: repo://slavik_bot/panel/routers/telemetry.py
  - id: openwiki-source-f06a85792b1b4065435c6587
    resource: repo://slavik_bot/providers_health.py
  - id: openwiki-source-4c7484a82c3fd798959c62a5
    resource: repo://slavik_bot/static/panel/api.js
  - id: openwiki-source-cd66c3543cebf9750da1249a
    resource: repo://slavik_bot/static/panel/app.js
  - id: openwiki-source-510c8fd0d66bdcabc33f7c45
    resource: repo://slavik_bot/static/panel/base.css
  - id: openwiki-source-2fd8818ae9f001f511333b44
    resource: repo://slavik_bot/static/panel/panel.css
  - id: openwiki-source-87a39c0af39502535a6010e5
    resource: repo://slavik_bot/static/panel/views/games.js
  - id: openwiki-source-f674d47bb97177e3137baa90
    resource: repo://slavik_bot/static/panel/views/telemetry_charts.js
  - id: openwiki-source-5d9127706effcd3d2c360529
    resource: repo://slavik_bot/static/panel/views/telemetry_exams.js
  - id: openwiki-source-3a6861cf875c94ce09a1c014
    resource: repo://slavik_bot/static/panel/views/telemetry_reviewer.js
  - id: openwiki-source-f64958aa25211e3167496b43
    resource: repo://slavik_bot/static/panel/views/telemetry.js
  - id: openwiki-source-d13c129048288b0b1d570c33
    resource: repo://slavik_bot/web_panel.py
  - id: openwiki-source-ce0a64f38957502ff6155fe3
    resource: repo://slavik_bot/web_ui.html
  - id: openwiki-source-8c6fb5b9ea176e7e4d27102f
    resource: repo://tests/test_duet_glm_art_browser_agent.py
generated: { by: "antigravity", at: "2026-12-14T12:52:29.429Z" }
---

# Веб-панель управления и REST API

> **Аналогия:** Slavik Control Panel — это приборная доска, прикрученная прямо к двигателю внутри того же процесса Python. Здесь нет отдельного фронтенд-сервера, Node-сборщика или микросервисов: FastAPI отдаёт HTML-каркас `web_ui.html`, вынесенный дизайн-слой `static/panel/base.css` + `panel.css` и нативные ES-модули из `static/panel/`, а все кнопки и графики обращаются напрямую к `Database`, `MemoryEngine`, `ChatGameManager`, `QuotaManager` и `SlavikUserbot` по закрытой сети Tailscale (`http://100.85.202.124:8790`).

---

## Схема взаимодействия фронтенда и бэкенда

```mermaid
flowchart LR
    BROWSER["Браузер Embro (Tailscale)"] -->|"GET / (Light Paper / Dark Graphite)"| HTML["web_ui.html + static/panel/base.css"]
    HTML -->|"ES import (?v=109)"| APP["static/panel/app.js (SlavikMemoryUI)"]
    APP --> V1["views/workbench.js (Recall Lab)"]
    APP --> V2["views/participants.js (Участники 360 + отношения)"]
    APP --> V3["views/world.js (Мир и Visual Entities)"]
    APP --> V4["views/graph.js (Граф Eq.2)"]
    APP --> V5["views/policy.js (Политика, Сон, Федерация, Бэкапы)"]
    APP --> V6["views/telemetry.js (+ charts, exams, reviewer)"]
    APP --> V7["views/games.js (Игры и Башня: Гримуар, PNG, тайм-аут)"]

    HTML -->|"fetch /api/* (Cookie / Bearer)"| MW["Security Middleware + require_auth (fail-closed CSRF)"]
    APP -->|"apiFetch /api/v2/* (AbortController)"| MW2["require_auth + verify_same_origin (CSRF)"]

    MW --> CORE["web_panel.py (классический операционный контур)"]
    MW2 --> R8["8 роутеров panel/routers/* (PanelContext)"]

    CORE --> RT["SlavikUserbot / Database / QuotaManager / SkillsForge / Sandbox"]
    R8 --> ME["MemoryEngine / ChatGameManager / RefEngine / telemetry_analytics"]
```

---

## Безопасность, авторизация и CSRF (`web_panel.py:175-320`, `panel/deps.py:21-42`)

1. **Закрытая поверхность:** FastAPI инициализируется с `docs_url=None, redoc_url=None` (отключены Swagger/Redoc), а HTTP middleware добавляет на каждый ответ `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, `Cross-Origin-Opener-Policy: same-origin` и `Cache-Control: no-store` для `/` и `/api/*` (`no-cache` для `/static/panel/*`).
2. **Fail-closed при пустом токене:** если `WEB_PANEL_TOKEN` не задан, `require_auth` блокирует весь API с `HTTP 401`.
3. **Отзываемые серверные сессии:** `POST /api/login` сравнивает токен через `secrets.compare_digest()`, выдаёт случайный 32-байтный `sid` (`secrets.token_urlsafe(32)`, срок 30 дней) в словарь `_active_sessions` и ставит cookie `slavik_token` с флагами `HttpOnly`, `SameSite=strict` (и `Secure` на HTTPS). **Исходный мастер-токен никогда не хранится в cookie.** В шапке панели вынесена явная кнопка выхода (`POST /api/logout`), немедленно отзывающая `sid` на сервере.
4. **Защита от брутфорса:** `_check_auth_rate(ip)` под `threading.Lock` блокирует IP после **10 неудачных попыток за 5 минут** (`HTTP 429`) как на `/api/login`, так и при `Authorization: Bearer ...`.
5. **Fail-closed CSRF-проверка `/api/*` и `/api/v2/*` (`verify_same_origin`):** внутри `require_auth` (а также в `/api/login` и `/api/logout`) для всех мутирующих (`POST`/`PATCH`/`PUT`/`DELETE`) cookie-запросов отклоняется `Origin: null` и отсутствие обоих заголовков `Origin`/`Referer` (`HTTP 403`), а при их наличии сверяется совпадение хоста с заголовком `Host`. Клиенты с `Authorization: Bearer ...` не подвержены ambient cookie CSRF и проходят свободно.

---

## Справочник REST API: классический контур `/api/*` (`slavik_bot/web_panel.py`)

| Группа | Методы и пути | Назначение |
| :--- | :--- | :--- |
| **UI и сессия** | `GET /`, `GET /panel` (`302 -> /#mem_workbench`), `POST /api/login`, `POST /api/logout` | Загрузка единой SPA-панели и управление сессией оператора |
| **Статус и диагностика** | `GET /api/status`, `GET /api/health`, `GET /api/traces`, `GET /api/events`, `GET /api/audit`, `DELETE /api/agenda/{item_id}` | Живые метрики бота (`SECRET_SETTINGS` скрывает `cliproxy_management_password` и `custom_llm_api_key`), Runtime Health (SQLite/WAL, RO-пул, **Camofox `browser.available` + `browser_agent_jobs`**, архив Тостера, Kimo MCP, TTS), трейсы, события JSONL, аудит и отмена напоминаний |
| **Модели, голос и 32 глобальные настройки** | `GET /api/models`, `GET /api/fish/search`, `POST /api/settings`, `GET /api/personas`, `POST /api/personas` | Список моделей (вкл. `custom/*` и `muse-ember` в `VISION_MODEL_RE`), поиск голосов Fish Audio, 100% синхронизация всех **32 глобальных настроек** между `web_panel.py` и вкладкой `#tab-models` `web_ui.html`: основные и вспомогательные модели (`chat_model`, `aux_model`, `vision_model`, `video_model`, `browser_agent_model`, `dream_model`, `afterthought_model`, `domain_study_model`, `video_director_model`, `video_director_effort`, `image_model`), дуэт GPT ↔ GLM (`style_coach_enabled`, `style_post_tool_enabled`, `style_coach_mode`, `style_coach_model`, `style_consult_model`, `style_coach_intensity`, `style_coach_prompt`), автономные тумблеры (`visual_qa_enabled`, `art_concepts_enabled`, `art_lessons_enabled`, `self_growth_enabled` — все булевые ключи нормализуются в `"0"`/`"1"`), TTS, `toster_archive_chats`, `history_keep_days` и произвольный OpenAI-совместимый провайдер `custom_llm_*` |
| **Чаты и активность** | `GET /api/chats`, `POST /api/chats/sync`, `PATCH /api/chats/{chat_id}`, `POST /api/chats/{chat_id}/sync_history`, `POST /api/chats/{chat_id}/backfill`, `POST /api/chats/{chat_id}/reindex`, `GET/POST /api/chats/{chat_id}/activity`, `POST /api/chats/{chat_id}/reset_budget`, `POST /api/chats/{chat_id}/reset`, `POST /api/chats/{chat_id}/pulse` | Управление 40+ параметрами чата через `ChatUpdateReq` (включая тумблер **`dream_enabled` — «Ночной сон (память)»** `id="cdrm_${cid}"` в `.chat-switch-grid`, `cross_chat_visible`, бейдж активной игры + кнопку остановки, синхронизацию 7 дней истории и сохранение состояния вкладок карточки), бэкфилл, переиндексация векторов и сброс `/reset` с автобэкапом |
| **Тарифы, подписки и ЧС** | `GET /api/tiers`, `PUT /api/tiers`, `POST /api/tiers/reset`, `GET/POST /api/subscriptions`, `GET/POST /api/ignore`, `DELETE /api/ignore/{item_id}` | Редактирование 5 тарифных множителей (`FREE..MAX`), выдача подписок/бонусов, управление игнор-листом |
| **Навыки, лор, стикеры, сейф** | `GET /api/skills/drafts`, `POST /api/skills/drafts/{id}/approve|reject`, `GET/POST/PUT/DELETE /api/lore...`, `GET /api/stickers`, `POST /api/stickers/seed`, `PATCH /api/stickers/{doc_id}`, `GET/PATCH/DELETE /api/media_vault...` | Модерация черновиков Skills Forge, база лора с `scope` (`global`/`chat`/`self_*`), редактированием и картинками, медиатека стикеров и файлы Медиа-сейфа |
| **Песочница и TG Auth** | `GET /api/sandbox/sessions`, `POST /api/sandbox/reset/{chat_id}`, `POST /api/sandbox`, `POST /api/auth/send_code|verify_code|verify_password` | Мониторинг/сброс Docker-контейнеров, тестовый чат-симулятор и полная переавторизация Telethon (включая 2FA-пароль) |

---

## Справочник REST API: модульный контур `/api/v2/*` (`slavik_bot/panel/routers/`)

Все 8 роутеров подключаются через `register_panel_v2()` (`panel/__init__.py:19-24`) с общим `PanelContext` и зависимостью `require_auth`:

| Роутер | Эндпоинты под `/api/v2` | Что делает |
| :--- | :--- | :--- |
| **`recall.py`** | `POST /recall/preview`, `GET /turns`, `GET /turns/{trace_id}/recall` | Симуляция `recall_system1(dry_run=True)` + предпросмотр `PromptAssembler` (KV-кэш хеши и бюджет токенов) без побочных эффектов |
| **`participants.py`** | `GET /chats/{chat_id}/people`, `GET /chats/{chat_id}/people/{user_id}`, `PATCH .../portrait`, `POST .../facts`, `POST .../aliases`, `POST /memory/{item_id}/changes`, `POST .../forget` | Карточка участника 360° (включая `stage_label` и таймлайн `relationship_events`), ручная правка с оптимистичной версией (`expected_version` -> `409 Conflict`) и GDPR `forget_user` |
| **`world.py`** | `GET /chats/{chat_id}/world`, `POST .../situations`, `POST .../culture`, `POST .../culture/publish`, `POST .../visual-entities`, `DELETE .../visual-entities/{slug}` | Культура L3, ситуации с Eq. 3 heat, принудительная публикация `memory_snapshots` и реестр `visual_entities` RefEngine 2.0 |
| **`graph.py`** | `GET /chats/{chat_id}/neighborhood`, `POST /edges`, `POST /edges/{edge_id}/suppress`, `POST /edges/{edge_id}/restore` | Интерактивная окрестность ассоциативного графа Eq. 2, ручное добавление рёбер, подавление шума (`suppressed_by_admin=1`) и восстановление |
| **`engine.py`** | `GET/PATCH/DELETE /policy/{scope_chat_id}`, `GET/POST /jobs`, `DELETE /jobs/{job_id}`, `GET /dreams`, `POST /dreams/{chat_id}/run`, `POST /exports`, `POST /backups`, `GET /chats/{chat_id}/federation`, `POST /federation/links`, `POST /federation/recompute`, `GET /chats/{chat_id}/artifacts`, **`GET /providers/health`**, **`POST /providers/cliproxy-password`** | Наследуемые политики Памяти 3.0, логи и dry-run Ночного сна, джобы System 2, экспорт, онлайн WAL-бэкапы, федерация Eq. 5 и **`v12.0` диагностика провайдеров + лимиты CliProxy** (`collect_providers_health` в `providers_health.py` + сохранение/сброс пароля Management API в SQLite без возврата в браузер) |
| **`telemetry.py`** (`/telemetry/*`) | `GET /summary`, `/turns`, `/turn/{turn_ref}`, `/decisions`, `/feedback`, `/events`, `/benchmark`, `/usage`, `/evolution`, `/runtime-health`, `POST /traces/{turn_id}/promote-case`, `GET /polygon`, `POST /polygon/verdict`, `GET /shadow/*`, `POST /pricing`, `GET/POST /snapshots`, `GET /evals*`, `GET/POST /reviews*` | Полный стек наблюдаемости: Examiner-First эволюция по 5 столпам, **Shadow Branch Benchmark**, 6-фазный Waterfall (включая `style_coach_ms`), `runtime-health` (SQLite/WAL, RO-пул, `toster_archive`, WarmPool), фильтры `style_coach`/`dream_completed`/`memory_initiative_scheduled` и биллинг ₽/$ |
| **`games.py`** (`/games/*`) | `GET /games/active`, `GET /games/{chat_id}/grimoire`, `GET /games/{chat_id}/board.png`, `POST /games/{chat_id}/timeout`, `POST /games/{chat_id}/stop`, `GET /games/{chat_id}/leaderboard` | Консоль «Игры и Башня»: список активных партий, полный Гримуар Рассказчика для Embro, живые PNG-рендеры Площади/Гримуара, смена тайм-аута ночи (`60..600с`), остановка и лидерборд |
| **`games_sim.py`** (`/games/sim/*`) | `POST /create-forum`, `POST /create-topics`, `POST /register-players`, `POST /inject`, `POST /poll-vote`, `POST /seed-vault-image`, `GET /inbox/{uid}`, `POST /clear` | Авторизованный (`require_auth`) многопользовательский тест-мост для виртуальных UID `999_000_000..999_000_999` с перехватом ЛС в `AntiBanSender._virtual_dm_inbox` |

---

## Виджет дашборда «Здоровье провайдеров и лимиты CliProxy» (`v12.0`)

На главной вкладке `#tab-dash` (`web_ui.html`, `#providersHealthCard`) под полосой `Runtime Health` добавлен живой диагностический виджет (`GET /api/v2/providers/health?probe_limits=0|1&force=0|1`, бэкенд `slavik_bot/providers_health.py`):
- **6 семантических карточек `<article class="ax-prov-card">` (`container-type: inline-size`):**
  1. **CliProxy:** доступность `/v1/models`, пинг (мс), число моделей, сводка аккаунтов (`active/total/limited` по провайдерам `codex`, `antigravity`, `xai`), вызовы/ошибки за 1 ч;
  2. **OpenCode Go:** статус ключа, кулдаун Decision-1 (`decision_cooldown_sec`), вызовы/ошибки за 1 ч;
  3. **OpenRouter:** активная видео-модель (`video_model`), число резервных STT-моделей (`WORD_TIME_MODELS`), вызовы/ошибки за 1 ч;
  4. **Fish Audio:** модель (`s3-pro-free`), счётчик верифицированных голосов ТостерСкрипт (`20`) и заблокированных неозвученных персонажей (`23`), вызовы/ошибки за 1 ч;
  5. **Google Direct STT:** число ключей, бейджи по моделям (`gemini-2.5-flash`, `gemini-2.5-flash-lite`, `gemini-3-flash-preview` — `active / 429 / dead`), максимальный остаток 429-кулдауна и статус аудио-прокси;
  6. **Видео-студия и Архив:** доступность `Kimo MCP`, объём `toster.db` (видео и фразы), число записей в `bad_speakers.json`, версия `yt-dlp` и JS-рантаймы (`deno`, `node`).
- **Таблица аккаунтов и лимитов CliProxy:** адаптивная семантическая таблица (`<div role="region" tabindex="0">` + `<table>` + `<th scope="row">` + `@container (width < 600px)` стекинг) с нативной полосой остатка квоты `<progress class="ax-quota-bar" max="100" value="...">` (раздельные правила `::-webkit-progress-value` и `::-moz-progress-bar` в `base.css`) и временем сброса. По кнопке «Лимиты CliProxy» опрашиваются живые квоты (кэш 180 с).
- **Безопасная настройка пароля Management API:** нативный `<details class="ax-cliproxy-cfg">` отправляет `CLIPROXY_MANAGEMENT_PASSWORD` на `POST /api/v2/providers/cliproxy-password` (хранится в SQLite `settings`, очищает поле ввода, никогда не возвращается в `/api/status`, `/api/settings` или `/api/v2/providers/health`; email и токены в ответах маскируются через `mask_account_label` / `_sanitize_status_message`).

---

## Zero-Bundler фронтенд и дизайн-система (`DESIGN.md`, `web_ui.html`, `static/panel/`)

- **Отсутствие сборки и модульность:** браузер загружает `slavik_bot/web_ui.html` (`3 496` строк, вкл. все 32 глобальные настройки и плитку статуса `Браузер / DeepSeek` в `dashRuntimeStrip`), дизайн-слои `static/panel/base.css` + `panel.css` и нативные ES-модули `static/panel/app.js` + `api.js` + экраны в `static/panel/views/`:
  1. `games.js` (Игры и Башня — живой Гримуар, PNG-рендер, тайм-аут, стоп, лидерборд);
  2. `telemetry.js` + `telemetry_charts.js` + `telemetry_exams.js` + `telemetry_reviewer.js`;
  3. `workbench.js` (Recall Lab — dry-run System 1 и KV-кэш);
  4. `participants.js` (Участники 360° и шкала отношений `stage_label` / `relationship_events`);
  5. `world.js` (Мир чата, ситуации, Visual Entities);
  6. `graph.js` (Граф связей памяти Eq. 2 с токенами `var(--series-*)`);
  7. `policy.js` (Политики с dirty-only PATCH и сбросом `DELETE`, Ночной сон, федерация Eq. 5, джобы, экспорт, WAL-бэкапы).
- **Дизайн-система (`DESIGN.md` — «Architectural Stationery»):** два калиброванных режима (`Light Paper` `#F4F4F1` и `Dark Graphite` `#101113`), единый кобальтовый акцент (`#2952FF` / `#6688FF`), шрифты **Onest** + **JetBrains Mono** с `tabular-nums`, фирменные **2-колоночные кубики чатов** с 4 трапециевидными вкладками-папками (`Лимиты`, `Ответы и права`, `Модели`, `Активность`) и компактными автоподстраивающимися числовыми квадратами `.num-sq` (`field-sizing: content`).

---

## Связи с другими подсистемами и последствия изменений

| Связанная страница | Характер связи | Последствия изменений |
| :--- | :--- | :--- |
| [Чат-игры, ведущий и движок «Башня»](../mechanisms/chat-games-and-clocktower.md) | Роутеры `games.py` / `games_sim.py` и экран `views/games.js` управляют живыми партиями и Гримуаром. | Изменения формата `build_storyteller_grimoire` или состояния партии отражаются в `views/games.js`. |
| [Память 3.0, ассоциативный граф и гибридный поиск](../mechanisms/memory-3-and-graph.md) | Все экраны Memory 3.0 работают напрямую через `MemoryEngine` (Single Authority). | Изменение структуры ответов `MemoryEngine` требует синхронного обновления `panel/routers/*` и `static/panel/views/*`. |
| [Наблюдаемость, бенчмарки, Shadow-полигон и ИИ-Экзаменатор](../mechanisms/observability-exams-and-ai-reviewer.md) | Роутер `telemetry.py` и модульный набор `views/telemetry*.js` визуализируют телеметрию и экзамены. | При изменении JS/CSS важно обновлять cache-bust query (`?v=109` в `web_ui.html`, `app.js` и `telemetry.js`). |
| [База данных SQLite, миграции и управление состоянием](./database-and-state.md) | `PATCH /api/chats/{chat_id}` опирается на `ChatUpdateReq` + `Database.update_chat().allowed`. | Пропуск поля в любой из двух точек приводит к тихому игнорированию настройки при сохранении. |
| [Глобальная архитектура и карта подсистем](../architecture/system-map.md) | Позиционирует `web_panel.py` как встроенную консоль управления внутри единого процесса. | — |

---

## Подтверждённые факты, наблюдения и рекомендации

### Подтверждённые факты
- Все маршруты `/api/*` и все 8 роутеров `/api/v2/*` используют единую зависимость `require_auth`, которая для мутирующих cookie-запросов вызывает fail-closed `verify_same_origin` (`web_panel.py:245-265`, `panel/deps.py:21-42`); дополнительно `verify_same_origin` вызывается в `/api/login` и `/api/logout`.
- Авторизация по cookie использует случайные отзываемые `sid` в памяти процесса; при рестарте сервиса `_active_sessions` очищается, и браузер запрашивает повторный ввод токена.
- `web_ui.html` (`3 496` строк) и `web_panel.py` (`1 038` строк) держат 100% паритет по всем 32 ключам `POST /api/settings` (закреплено регрессионным тестом `test_web_panel_settings_full_parity_with_ui` в `tests/test_duet_glm_art_browser_agent.py`), а секреты `SECRET_SETTINGS` (`cliproxy_management_password`, `custom_llm_api_key`) фильтруются из `/api/status` и `/api/settings`.

### Рекомендации
- Продолжать поэтапный вынос оставшихся классических вкладок (тарифы, лор, стикеры, медиа-сейф) из `web_ui.html` в компактные ES-модули `static/panel/views/`, следуя образцу `games.js` и `telemetry.js`.
