---
type: "Справочник"
title: "Технический долг, архитектурные риски и дорожная карта"
description: "Уровень 5: актуальный аудит монолитов Slavik Bot (arch score 11.3/15, 7 монолитов свыше 2 000 строк, tools.py 1 922 строк и набора доменных файла), инварианты тестов и Конституции AGENTS.md, закрытые риски и приоритеты развития."
tags:
  - governance
  - tech-debt
  - monoliths
  - blast-radius
  - architecture-audit
verified:
  - by: openwiki/0.9.0
    at: 2026-12-24T04:14:59.557Z
sources:
  - id: openwiki-source-8037e2358a2c4f9b2c722a11
    resource: repo://AGENTS.md
  - id: openwiki-source-0612ff143250c43ebbfbb3ba
    resource: repo://PRODUCT.md
  - id: openwiki-source-2eb541d46bb544ba6f513638
    resource: repo://slavik_bot/evolution_scoring.py
  - id: openwiki-source-3c63c6b5722604aabe07fb0d
    resource: repo://slavik_bot/memory.py
  - id: openwiki-source-b68b760abb2f61ae01f3e8ae
    resource: repo://slavik_bot/tool_domains/_shared.py
  - id: openwiki-source-62640df9a45a30d950616eae
    resource: repo://slavik_bot/tool_domains/chat_history.py
  - id: openwiki-source-d2fee580b7705edc07a28094
    resource: repo://slavik_bot/tools.py
  - id: openwiki-source-df076c588ed1528ddb543772
    resource: repo://tests/test_audit_fixes.py
  - id: openwiki-source-ae35fbdae414f2af7a5fbb0b
    resource: repo://tests/test_v103_review_hardening.py
  - id: openwiki-source-3e993daaf7d98d86822a2391
    resource: repo://tests/test_v78_perf_and_timeouts.py
  - id: openwiki-source-54dfed9a2a1a6265c6d787b2
    resource: repo://tests/test_v89_openwiki_p1_fixes.py
generated: { by: "codex", at: "2026-12-24T04:14:59.557Z" }
---

# Технический долг, архитектурные риски и дорожная карта

> **Зачем нужна эта страница:** когда проект быстро развивается с участием ИИ-агентов, главный риск — «тихое усложнение»: ключевые файлы разрастаются, а неосторожная правка ломает скрытые контракты, KV-кэш или голос бота. Эта страница даёт **Embro** честную карту текущего технического долга, автоматических стражей и приоритетов развития.

---

## 1. Подтверждённые факты: аудит монолитов (`arch score 11.3 / 15`)

По замеру `inspect_codebase_architecture()` (`slavik_bot/evolution_scoring.py`) фасад `slavik_bot/tools.py` (**`1 922` строк**) удерживается ниже порога монолита `2 000` строк за счёт **набора модулей** в `slavik_bot/tool_domains/` (включая `browser.py`, `browser_agent.py`, `browser_files.py`, `web_suite.py`, `web_dispatch.py`, `sandbox_bridge.py`, `toster_archive.py`, `archive_find.py`, `archive_mashup.py`, `dispatch.py`, `schemas.py` и др.), а новые крупные подсистемы (`free_web_search.py`, `image_utils.py`, `art_evidence.py`, `art_lessons.py`, `forum_delivery.py`, `flight.py`, `scenes.py`) выделены в отдельные файлы.

Текущие **7 монолитов свыше 2 000 строк**:

| Файл | Строк | Что смешано внутри | Риск изменений |
|---|---:|---|---|
| `slavik_bot/tg_client.py` | 6 497 | Приём событий Telethon, игнор-лист, альбомы, Decision-1, дуэт `StyleCoach` (вход + пост-тул), `_generate_and_send_reply`, динамическое подключение `browser`/`browser_agent`, on-demand STT, телеметрия, тикер `media_outbox`, Sleep Cycle. | **Критический** — главный оркестратор системы. |
| `slavik_bot/db.py` | 5 966 | Схема `SCHEMA_SQL`, `MIGRATIONS`, `_write_lock`, RO WAL-пул, CRUD чатов/сообщений/квот/медиа/игр/телеметрии, атомарный бэкап `export_chat_context`. | **Критический** — единая точка хранения состояния. |
| `slavik_bot/memory_engine/engine.py` | 3 998 | Запись фактов/портретов, lock-free RO System 1 recall с RAM-кэшем ≤50 мс, Eq.1/Eq.2 граф, федерация, System 2 и GDPR `forget_user` (вплотную к порогу 4 000 строк). | **Высокий** — влияет на точность контекста и latency каждого хода. |
| `slavik_bot/llm.py` | 3 923 | Роутинг OpenCode Go / CliProxy / OpenRouter / `custom/*` / Google GenAI / Fish Audio, адаптивный `reasoning_effort`, KV-cache affinity, Decision-1 / `scaledown/classify-1`, Vision / `muse-ember`, STT и генерация изображений. | **Критический** — общая шина всех ИИ-вызовов. |
| `slavik_bot/art_pipeline.py` | 3 503 | Prompt Master (style/framing lock + точная геометрия рук), подбор референсов, мульти-арт батчинг с `TurnAlbum`, Visual QA (вкл. хиральность кистей), авто-ремонт и доставка. | **Средний/Высокий** — чувствителен к качеству референсов и Ст. 6 Конституции. |
| `slavik_bot/web_ui.html` | 3 496 | Разметка админки (все 32 глобальные настройки, здоровье провайдеров и Camofox/DeepSeek) и inline-JS классических вкладок рядом с ES-модулями `static/panel/`. | **Высокий** — монолит фронтенда без сборки. |
| `slavik_bot/commands.py` | 2 685 | Текстовые команды владельца и участников в Telegram (`/слречь`, `/слартопыт`, `/слрежим`, `/славик сброс` и др.). | **Средний** — пересекается с частью операций веб-панели. |

### Закрытые риски последних волн

1. **Безопасность браузера, веб-поиска, `StreamMoments` и админки:** закрыты SSRF (`assert_public_url`, запрет локальных адресов и непубличных портов в `browser.py`/`browser_agent.py`/`free_web_search.py`), утечка чужих вкладок (субагент `browser_agent` закрывает только свои `opened_tabs`, принудительно держит `send=False` и оборачивает текст страниц в `wrap_untrusted`), fail-closed CSRF (`Origin`/`Referer`) и скрытие секретов (`SECRET_SETTINGS`: `cliproxy_management_password`, `custom_llm_api_key`).
2. **Контракты дуэта и админ-панели:** исправлена передача `assistant` без висячих `tool_calls` на `last_step` в пост-туловом проходе `tg_client.py`, нормализация всех булевых флагов (`"0"`/`"1"`) в `POST /api/settings`, 100% паритет всех 32 глобальных настроек между `web_panel.py` и `web_ui.html`, а также доставка скриншот-артефактов `browser_agent`.
3. **Экономика токенов и квот:** снижен расход `opencode-go/gemini-embedding-2` (~−81% API-вызовов в проде за счёт гейта короткого шума `is_worth_msg_embedding`, 30-секундного батчинга до 48 и lexical-first подбора стикеров) и урезан некэшируемый `dyn_ctx`, сохранён бюджет `TOOL_SCHEMAS < 31 100` (подключение `browser` и `browser_agent` динамически вне базового списка).
4. **Надёжность доставки и релизов:** `forum_delivery.py` сохраняет темы форума Telegram, `media_outbox.py` досылает отложенные рендеры, `_Server` в `main.py` корректно обрабатывает `SIGTERM`, а `scripts/restart_guard.py` защищает от обрыва активных задач при рестарте на Kubik.

---

## 2. Матрица последствий изменений (Blast Radius) и жёсткие контракты тестов

```mermaid
flowchart LR
    subgraph HighRisk["Зона максимального blast radius"]
        DB["db.py (схема + WAL/RO + бэкапы)"]
        TG["tg_client.py (_generate_and_send_reply)"]
        LLM["llm.py (роутинг + effort + кэш)"]
        TOOLS["tools.py + tool_domains/* (54 тула + browser)"]
        ART["art_pipeline.py (Prompt Master + QA)"]
    end

    subgraph Guardrails["Жёсткие автоматические стражи в tests/"]
        AST["test_audit_fixes.py::test_h1_static_ast_signatures"]
        SRC["test_v78_perf_and_timeouts.py (inspect.getsource)"]
        PEAK["test_peak8.py + test_duet_glm_art_browser_agent.py"]
        V103["test_v103_review_hardening.py (реальная DB)"]
    end

    DB --> TG
    DB --> TOOLS
    LLM --> TG
    LLM --> TOOLS
    ART --> TOOLS
    AST -.->|"Проверяет self.* и кросс-атрибуты"| HighRisk
    SRC -.->|"Проверяет таймауты и ro_sem"| TG
    PEAK -.->|"Проверяет бюджеты, дуэт, browser_agent и паритет панели"| HighRisk
    V103 -.->|"Проверяет SSRF, history_sync, ЧС, TurnAlbum, QA, chat_info"| HighRisk
```

### Жёсткие контракты, о которых обязан знать каждый агент

1. **Конституция разработки (`AGENTS.md#L18-L41`):** 10 статей свободного обучаемого агента (анти-костыльный закон, свобода решений модели, 4 рычага улучшений, речевая ДНК `persona.py`, провайдерная фильтрация артов в ст. 6, проверка фактов, права памяти и приёмка по наблюдаемому результату) + 6 правил регламента (включая обязательный `scripts/restart_guard.py` перед рестартом на Kubik и проверку голоса через `scripts/voice_exam.py`).
2. **Статический AST-анализ сигнатур (`tests/test_audit_fixes.py#L69-L145`):** парсит AST `slavik_bot/*.py` и через `inspect.signature` проверяет вызовы `self.<method>()` и кросс-модульные атрибуты.
3. **Инспекция исходного кода (`tests/test_v78_perf_and_timeouts.py#L33-L51`):** фиксирует сохранение бюджетов (`DEFAULT_EXEC_TIMEOUT_SEC == 150.0`, `RPC_EXTRA_BUDGET_SEC == 540.0`, `MAX_RPC_PER_EXEC == 80`, `MAX_TURN_WALL_SEC == 900.0`), таймаутов в `_generate_and_send_reply` и `ro_sem = asyncio.Semaphore(6)`.
4. **Контракты бюджетов и паритета (`test_peak8.py`, `test_duet_glm_art_browser_agent.py`, `test_v103_review_hardening.py`):** `static_sys ≤ 18 500` символов, **54** базовые схемы `TOOL_SCHEMAS < 31 100` символов (с префиксом `КОГДА:`), 100% паритет всех 32 ключей `web_panel.py` `allowed` с `web_ui.html`, и реальные SQLite-контракты безопасности (`StreamMoments`, `history_sync`, `TurnAlbum`, ЧС, `chat_info`).

---

## 3. Гипотезы и наблюдения

- **`memory_engine/engine.py` (3 998 строк) вплотную к порогу 4 000:** следующая фича памяти без выноса модуля пробьёт порог — рекомендуется предварительно вынести recall/formatting в отдельный модуль.
- **Рост `tg_client.py` (6 497) и `db.py` (5 966):** оба файла остаются крупнейшими монолитами; вынесение изолированных блоков (например, пост-туловой режиссуры и маршрутизации входящих событий из `tg_client.py`) снизит когнитивную нагрузку на ревью.
- **Синхронизация публичного и приватного репозиториев:** приватный `origin` на Kubik хранит локальные наборы `benchmarks/cases/` и служебные конфиги, тогда как публичный `github` (`Codekeeper45/slavik-bot`) поддерживается очищенным от реальных переписок, ID и приватных фикстур.

---

## 4. Рекомендации по безопасному развитию (приоритеты)

| Приоритет | Направление | Конкретное действие | Ожидаемый эффект |
|---|---|---|---|
| **P1** | Удержать `memory_engine/engine.py` < 4 000 и разгрузить `tg_client.py` | Вынести сборку System 1/recall-форматтера из `engine.py` и обработчики реакций/пост-тулового цикла из `tg_client.py` при сохранении `test_h1` и `test_v78`. | Рост архитектурного балла выше `12.5 / 15` и более безопасные правки. |
| **P2** | Декомпозиция `db.py` и `llm.py` | Разделить `db.py` на доменные репозитории (`chats`, `messages`, `telemetry`) и вынести TTS/STT-адаптеры из `llm.py`. | Снижение blast radius и упрощение модульного тестирования. |
| **P2** | Модуляризация `web_ui.html` | Постепенно переносить классические вкладки `web_ui.html` (`3 496` строк) в ES-модули `static/panel/views/*.js`, сохраняя нулевую сборку и паритет настроек. | Облегчение поддержки интерфейса без усложнения деплоя на ARM64. |
| **P3** | Контроль голоса и качества через теневые прогоны | Проверять любые правки `SLAVIK_DEEP_PROMPT`, `StyleCoach` и `art_pipeline` на живых shadow-реплеях и `scripts/voice_exam.py` перед продом. | Защита от регрессий характера и качества артов. |

---

## Связанные страницы
- [Быстрый старт и карта документации Slavik Bot](../quickstart.md)
- [Глобальная архитектура и карта подсистем Slavik Bot](../architecture/system-map.md)
- [Конфигурация, деплой и тестовая база](../reference/config-deployment-and-tests.md)
- [Инструменты, браузер-субагент, видео-режиссёр, Docker-песочница и навыки](../mechanisms/tools-sandbox-and-skills.md)
- [Веб-панель управления и REST API](../reference/web-panel-and-api.md)
