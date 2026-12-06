---
type: "Справочник"
title: "Веб-панель управления и REST API"
description: "Уровень 4: архитектура Slavik Control Panel v10.6 (FastAPI, авторизация и CSRF, zero-bundler фронтенд web_ui.html + static/panel/*, DESIGN.md), переключатель «Ночной сон (память)» (dream_enabled) в карточке чата, эндпоинты /api/* и /api/v2/* (Shadow Bench 233 кейса)."
tags:
  - reference
  - web-panel
  - fastapi
  - rest-api
  - security
  - frontend
verified:
  - by: openwiki/0.9.0
    at: 2026-12-06T16:51:51.456Z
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
  - id: openwiki-source-86ded913ea398d770e1ad6b0
    resource: repo://slavik_bot/panel/routers/telemetry.py
  - id: openwiki-source-4c7484a82c3fd798959c62a5
    resource: repo://slavik_bot/static/panel/api.js
  - id: openwiki-source-cd66c3543cebf9750da1249a
    resource: repo://slavik_bot/static/panel/app.js
  - id: openwiki-source-2fd8818ae9f001f511333b44
    resource: repo://slavik_bot/static/panel/panel.css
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
generated: { by: "antigravity", at: "2026-12-06T16:51:51.456Z" }
---

# Веб-панель управления и REST API

> **Аналогия:** Slavik Control Panel — это приборная доска, прикрученная прямо к двигателю внутри того же процесса Python. Здесь нет отдельного фронтенд-сервера, Node-сборщика или микросервисов: FastAPI отдаёт один HTML-каркас `web_ui.html` и нативные ES-модули из `static/panel/`, а все кнопки и графики обращаются напрямую к `Database`, `MemoryEngine`, `QuotaManager` и `SlavikUserbot` по закрытой сети Tailscale (`http://100.85.202.124:8790`).

---

## Схема взаимодействия фронтенда и бэкенда

```mermaid
flowchart LR
    BROWSER["Браузер Embro (Tailscale)"] -->|"GET / (Light Paper / Dark Graphite)"| HTML["web_ui.html (кубики чатов, тарифы, скиллы, песочница)"]
    HTML -->|"ES import"| APP["static/panel/app.js (SlavikMemoryUI)"]
    APP --> V1["views/workbench.js (Recall Lab)"]
    APP --> V2["views/participants.js (Участники 360)"]
    APP --> V3["views/world.js (Мир и Visual Entities)"]
    APP --> V4["views/graph.js (Граф Eq.2)"]
    APP --> V5["views/policy.js (Политика, Федерация, Бэкапы)"]
    APP --> V6["views/telemetry.js (+ telemetry_charts.js + telemetry_reviewer.js)"]

    HTML -->|"fetch /api/* (Cookie / Bearer)"| MW["Security Middleware + require_auth (CSRF)"]
    APP -->|"apiFetch /api/v2/* (AbortController)"| MW2["require_auth + verify_same_origin (CSRF)"]

    MW --> CORE["web_panel.py (классический операционный контур)"]
    MW2 --> R6["6 роутеров panel/routers/* (PanelContext)"]

    CORE --> RT["SlavikUserbot / Database / QuotaManager / SkillsForge / Sandbox"]
    R6 --> ME["MemoryEngine / RefEngine / telemetry_analytics / benchmark_suite"]
```

---

## Безопасность, авторизация и CSRF (`web_panel.py:166-312`, `panel/deps.py`)

1. **Закрытая поверхность:** FastAPI инициализируется с `docs_url=None, redoc_url=None` (отключены Swagger/Redoc), а HTTP middleware добавляет на каждый ответ `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, `Cross-Origin-Opener-Policy: same-origin` и `Cache-Control: no-store` для `/` и `/api/*`.
2. **Fail-closed при пустом токене:** если `WEB_PANEL_TOKEN` не задан, `require_auth` блокирует весь API с `HTTP 401`.
3. **Отзываемые серверные сессии:** `POST /api/login` сравнивает токен через `secrets.compare_digest()`, выдаёт случайный 32-байтный `sid` (`secrets.token_urlsafe(32)`, срок 30 дней) в словарь `_active_sessions` и ставит cookie `slavik_token` с флагами `HttpOnly`, `SameSite=strict` (и `Secure` на HTTPS). **Исходный мастер-токен никогда не хранится в cookie.** `POST /api/logout` немедленно удаляет `sid` на сервере.
4. **Защита от брутфорса:** `_check_auth_rate(ip)` под `threading.Lock` блокирует IP после **10 неудачных попыток за 5 минут** (`HTTP 429`) как на `/api/login`, так и при `Authorization: Bearer ...`.
5. **Единая CSRF-проверка `/api/*` и `/api/v2/*` (`verify_same_origin`):** внутри `require_auth` (а также в `/api/login` и `/api/logout`) для всех мутирующих (`POST`/`PATCH`/`PUT`/`DELETE`) cookie-запросов сверяется совпадение хоста `Origin`/`Referer` с заголовком `Host` (при несовпадении — `HTTP 403`). Клиенты с `Authorization: Bearer ...` не подвержены ambient cookie CSRF и проходят свободно.

---

## Справочник REST API: классический контур `/api/*` (`slavik_bot/web_panel.py`)

| Группа | Методы и пути | Назначение |
| :--- | :--- | :--- |
| **UI и сессия** | `GET /`, `GET /panel` (`302 -> /#mem_workbench`), `POST /api/login`, `POST /api/logout` | Загрузка единой SPA-панели и управление сессией оператора |
| **Статус и диагностика** | `GET /api/status`, `GET /api/health`, `GET /api/traces`, `GET /api/events`, `GET /api/audit`, `DELETE /api/agenda/{item_id}` | Живые метрики бота, здоровье подсистем, недавние трейсы, события JSONL, аудит и отмена напоминаний |
| **Модели, голос и настройки** | `GET /api/models`, `GET /api/fish/search`, `POST /api/settings`, `GET /api/personas`, `POST /api/personas` | Список доступных моделей OpenCode Go/CliProxy, поиск голосов Fish Audio, глобальные настройки, CRUD персон |
| **Чаты и активность** | `GET /api/chats`, `POST /api/chats/sync`, `PATCH /api/chats/{chat_id}`, `POST /api/chats/{chat_id}/sync_history`, `POST /api/chats/{chat_id}/backfill`, `POST /api/chats/{chat_id}/reindex`, `GET/POST /api/chats/{chat_id}/activity`, `POST /api/chats/{chat_id}/reset_budget`, `POST /api/chats/{chat_id}/reset`, `POST /api/chats/{chat_id}/pulse` | Управление 40+ параметрами чата через `ChatUpdateReq` (включая тумблер **`dream_enabled` — «Ночной сон (память)»** в `.chat-switch-grid` карточки чата, `web_ui.html#L3684`, сохраняемый единым путём `saveChat()` → `PATCH /api/chats/{chat_id}`), синхронизация истории (`background=True` либо `time_budget_sec=45.0`), бэкфилл, переиндексация векторов и защищённый сброс `/reset` с автобэкапом `db.export_chat_context(chat_id)` |
| **Тарифы, подписки и ЧС** | `GET /api/tiers`, `PUT /api/tiers`, `POST /api/tiers/reset`, `GET/POST /api/subscriptions`, `GET/POST /api/ignore`, `DELETE /api/ignore/{item_id}` | Редактирование 5 тарифных множителей (`FREE..MAX`), выдача подписок/бонусов, управление игнор-листом |
| **Навыки, лор, стикеры, сейф** | `GET /api/skills/drafts`, `POST /api/skills/drafts/{id}/approve|reject`, `GET/POST/DELETE /api/lore...`, `GET /api/stickers`, `POST /api/stickers/seed`, `PATCH /api/stickers/{doc_id}`, `GET/PATCH/DELETE /api/media_vault...` | Модерация черновиков Skills Forge, база лора с картинками, медиатека стикеров и файлы Медиа-сейфа |
| **Песочница и TG Auth** | `GET /api/sandbox/sessions`, `POST /api/sandbox/reset/{chat_id}`, `POST /api/sandbox`, `POST /api/auth/send_code|verify_code|verify_password` | Мониторинг/сброс Docker-контейнеров, тестовый чат-симулятор и интерактивная переавторизация Telethon |

---

## Справочник REST API: модульный контур `/api/v2/*` (`slavik_bot/panel/routers/`)

Все 6 роутеров подключаются через `register_panel_v2()` (`panel/__init__.py:17-22`) с общим `PanelContext` и зависимостью `require_auth_v2`:

| Роутер | Эндпоинты под `/api/v2` | Что делает |
| :--- | :--- | :--- |
| **`recall.py`** | `POST /recall/preview`, `GET /turns`, `GET /turns/{trace_id}/recall` | Симуляция `recall_system1(dry_run=True)` + предпросмотр `PromptAssembler` (KV-кэш хеши и бюджет токенов) без побочных эффектов |
| **`participants.py`** | `GET /chats/{chat_id}/people`, `GET /chats/{chat_id}/people/{user_id}`, `PATCH .../portrait`, `POST .../facts`, `POST .../aliases`, `POST /memory/{item_id}/changes`, `POST .../forget` | Карточка участника 360°, ручная правка портрета/фактов/алиасов с оптимистичной версией (`expected_version` -> `409 Conflict`) и запуск GDPR `forget_user` |
| **`world.py`** | `GET /chats/{chat_id}/world`, `POST .../situations`, `POST .../culture`, `POST .../culture/publish`, `POST .../visual-entities`, `DELETE .../visual-entities/{slug}` | Культура L3, ситуации с Eq. 3 heat, принудительная публикация `memory_snapshots` и реестр `visual_entities` RefEngine 2.0 |
| **`graph.py`** | `GET /chats/{chat_id}/neighborhood`, `POST /edges`, `POST /edges/{edge_id}/suppress`, `POST /edges/{edge_id}/restore` | Интерактивная окрестность ассоциативного графа Eq. 2, ручное добавление рёбер, постоянное подавление шума (`suppressed_by_admin=1`) и восстановление |
| **`engine.py`** | `GET/PATCH /policy/{scope_chat_id}`, `GET/POST /jobs`, `DELETE /jobs/{job_id}`, `POST /exports`, `POST /backups`, `GET /chats/{chat_id}/federation`, `POST /federation/links`, `POST /federation/recompute`, `GET /chats/{chat_id}/artifacts` | Наследуемые политики Памяти 3.0, фоновые джобы System 2, экспорт памяти, онлайн WAL-бэкапы, управление кросс-чат федерацией Eq. 5 и версиями артефактов |
| **`telemetry.py`** (`/telemetry/*`) | `GET /summary`, `/turns`, `/turn/{turn_ref}`, `/decisions`, `/feedback`, `/events`, `/benchmark`, `/usage`, `/evolution`, `/runtime-health`, `POST /traces/{turn_id}/promote-case`, `GET /polygon`, `POST /polygon/verdict`, `GET /shadow/catalog`, `POST /shadow/run`, `GET /shadow/jobs`, `POST /shadow/jobs/{id}/cancel`, `GET/DELETE /shadow/branches...`, `POST /shadow/branches/gc`, `GET /shadow/matrix/{run_id}`, `POST /shadow/runs/{run_id}/examiner`, `POST /pricing`, `GET/POST /snapshots`, `GET /evals`, `/evals/{run_id}`, `POST /evals/run`, `GET /reviews/status`, `POST /reviews/config`, `GET /review-pack`, `GET/POST /reviews`, `PATCH /reviews/{review_id}/action/{item_id}` | Полный стек наблюдаемости `v10.3`: Examiner-First эволюция по 5 столпам, **229-кейсовый Shadow Branch Benchmark** (профили `smoke/regressions/field/implicit/frontier/gauntlet/full`, Матрица регрессий, 24ч ветки, оверлей ИИ-Экзаменатора), 1-клик промоушен трейса в кейс, `runtime-health` (`SandboxWarmPool` + диск), Полигон Omni AI, 6-фазный Waterfall и биллинг ₽/$ |

---

## Zero-Bundler фронтенд и дизайн-система (`DESIGN.md`, `web_ui.html`, `static/panel/`)

- **Отсутствие сборки:** браузер напрямую загружает `slavik_bot/web_ui.html`, единый CSS-мост `static/panel/panel.css?v=93` (с адаптивными токенами серий графиков `--series-1..8` для `Light Paper` и `Dark Graphite`) и нативные ES-модули `static/panel/app.js?v=93` + `api.js` (с `AbortController`, режимом `rawText` для Markdown-паков и корректными булевыми атрибутами в `el()`) + экраны в `static/panel/views/`:
  1. `telemetry.js` (Сводный + Runtime скор + 6-фазный Waterfall), `telemetry_charts.js` (кривая эволюции, 5 Examiner-First столпов `/30, /25, /15, /15, /15`), `telemetry_exams.js` (`534` строки: запуск **229-кейсового** Shadow Branch бенчмарка, профили `smoke/regressions/field/implicit/frontier/gauntlet/full`, inline-превью артефактов, сравнение `Run A vs Run B`, Матрица регрессий и 24ч ветки) и `telemetry_reviewer.js` (скоринг и разбор ходов ИИ-Экзаменатора);
  2. `workbench.js` (Recall Lab — dry-run System 1 и KV-кэш);
  3. `participants.js` (Участники 360°);
  4. `world.js` (Мир чата, ситуации, Visual Entities);
  5. `graph.js` (Граф связей памяти Eq. 2);
  6. `policy.js` (Политики `lite/pro/ultra`, федерация Eq. 5, джобы, экспорт, WAL-бэкапы).
- **Дизайн-система (`DESIGN.md` — «Architectural Stationery»):** два калиброванных режима (`Light Paper` `#F4F4F1` и `Dark Graphite` `#101113`), единый кобальтовый акцент (`#2952FF` / `#6688FF`), шрифты **Onest** + **JetBrains Mono** с `tabular-nums`, фирменные **2-колоночные кубики чатов** с 4 трапециевидными вкладками-папками (`Лимиты`, `Ответы и права`, `Модели`, `Активность`) и компактными автоподстраивающимися числовыми квадратами `.num-sq` (`field-sizing: content`), без «рамок в рамках» и текстовых ореолов.

---

## Связи с другими подсистемами и последствия изменений

| Связанная страница | Характер связи | Последствия изменений |
| :--- | :--- | :--- |
| [Продукт Slavik Bot: назначение, возможности и сценарии](../product/overview-and-scenarios.md) | Описывает операторские сценарии Embro поверх этих экранов. | — |
| [Память 3.0, ассоциативный граф и гибридный поиск](../mechanisms/memory-3-and-graph.md) | Все 5 экранов Memory 3.0 работают напрямую через `MemoryEngine` (Single Authority). | Изменение структуры ответов `MemoryEngine` требует синхронного обновления `panel/routers/*` и `static/panel/views/*`. |
| [Наблюдаемость, бенчмарки, Shadow-полигон и ИИ-Экзаменатор](../mechanisms/observability-exams-and-ai-reviewer.md) | Роутер `telemetry.py` и модульный набор `views/telemetry.js` + `telemetry_charts.js` + `telemetry_exams.js` + `telemetry_reviewer.js` визуализируют всю наблюдаемость v8.8–v9.3. | При изменении JS/CSS важно обновлять cache-bust query (`?v=93` в `web_ui.html`, `app.js` и `telemetry.js`), иначе браузер может держать старый модуль. |
| [База данных SQLite, миграции и управление состоянием](./database-and-state.md) | `PATCH /api/chats/{chat_id}` опирается на `ChatUpdateReq` + `Database.update_chat().allowed`. | Пропуск поля в любой из двух точек приводит к тихому игнорированию настройки при сохранении. |
| [Глобальная архитектура и карта подсистем](../architecture/system-map.md) | Позиционирует `web_panel.py` как встроенную консоль управления внутри единого процесса. | — |

---

## Подтверждённые факты, наблюдения и рекомендации

### Подтверждённые факты
- Все маршруты `/api/*` и все 6 роутеров `/api/v2/*` используют единую зависимость `require_auth`, которая для мутирующих cookie-запросов вызывает `verify_same_origin` (`web_panel.py:232-277`, `panel/deps.py:21`); дополнительно `verify_same_origin` вызывается в `/api/login` и `/api/logout`.
- Авторизация по cookie использует случайные отзываемые `sid` в памяти процесса; при рестарте сервиса `_active_sessions` очищается, и браузер запрашивает повторный ввод токена.
- `POST /api/chats/{chat_id}/reset` (`web_panel.py#L605`) гарантированно создаёт приватный gzip-бэкап через `db.export_chat_context(chat_id)` до очистки контекста, `POST /api/chats/{chat_id}/sync_history` (`#L561`) поддерживает `background=True` либо ограничение `time_budget_sec=45.0`, а включение чата в `PATCH /api/chats/{chat_id}` (`#L550`) запускает фоновую дозагрузку `heal_recent_history`.
- `static/panel/views/telemetry.js` модульно разделён на `telemetry.js`, `telemetry_charts.js`, `telemetry_exams.js` (`534` строки: 229-кейсовый Shadow Benchmark Launcher, inline-превью артефактов, сравнение `Run A vs Run B`, Матрица регрессий) и `telemetry_reviewer.js`.

### Наблюдения и техдолг
- `web_ui.html` (`4 316` строк) остаётся крупным единым файлом классических вкладок (чаты с `.ax-switch` переключателем `cdrm_${cid}` для `dream_enabled`, тарифы, лор, стикеры, песочница).

### Рекомендации
- Постепенно выносить оставшиеся классические вкладки из `web_ui.html` в компактные ES-модули `static/panel/views/`, следуя образцу декомпозиции `telemetry.js`.
