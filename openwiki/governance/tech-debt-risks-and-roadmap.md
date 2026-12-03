---
type: "Справочник"
title: "Технический долг, архитектурные риски и дорожная карта"
description: "Актуальный аудит монолитов Slavik Bot v9.6 после декомпозиции tools.py (8 434 → 1 380 строк), матрица blast radius, жёсткие контракты тестов и приоритеты развития."
tags: [governance, tech-debt, monoliths, blast-radius, architecture-audit, v9-6]
verified:
  - by: openwiki/0.9.0
    at: 2026-12-03T18:57:47.960Z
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
  - id: openwiki-source-3e993daaf7d98d86822a2391
    resource: repo://tests/test_v78_perf_and_timeouts.py
  - id: openwiki-source-54dfed9a2a1a6265c6d787b2
    resource: repo://tests/test_v89_openwiki_p1_fixes.py
  - id: openwiki-source-498f2316aad080cb291fdedd
    resource: repo://tests/test_v90_root_cause_upgrades.py
generated: { by: "antigravity", at: "2026-12-03T18:57:47.960Z" }
---

# Технический долг, архитектурные риски и дорожная карта

> **Зачем нужна эта страница:** когда проект быстро растёт руками ИИ-агентов, главный риск — «тихое усложнение»: файлы превращаются в монолиты, а неосторожная правка ломает скрытые контракты в тестах. Эта страница даёт Owner актуальную карту рисков и архитектурного долга на версии **v9.6**.

---

## 1. Подтверждённые факты: аудит монолитов (`v9.6`, балл архитектуры `11.3 / 15`)

В **v9.6** главный исторический монолит **`slavik_bot/tools.py` сокращён с `8 434` до `1 380` строк** и полностью выведен из списка монолитов `>2 000` строк (`inspect_codebase_architecture()` в `slavik_bot/evolution_scoring.py`): его логика разложена на 11 модулей внутри `slavik_bot/tool_domains/` (каждый `<2 000` строк, подключённых к `ToolExecutor` как миксины и доменные хелперы без ломки публичного API и AST-стража).

На текущий момент в кодовой базе **38 тестовых файлов**, **31 модульный файл** и **7 оставшихся монолитов >2 000 строк** (штраф монолитов снизился до **`−3.7`**):

| Файл | Строк | Что смешано внутри | Риск изменений |
|---|---:|---|---|
| `slavik_bot/tg_client.py` | 4 354 | Приём событий Telethon, дедупликация, альбомы, Decision-1, оркестрация хода `_generate_and_send_reply`, 6-фазная телеметрия, валидация `#msg_id`, idle-gated Sleep Cycle. | **Критический** — главный оркестратор системы. |
| `slavik_bot/web_ui.html` | 4 245 | Разметка всей админки, встроенные стили и inline-JavaScript классических вкладок рядом с подключением ES-модулей `static/panel/`. | **Высокий** — трудно ревьюить без дальнейшего выноса в `static/panel/views/`. |
| `slavik_bot/db.py` | 4 155 | Вся схема `SCHEMA_SQL`, `MIGRATIONS`, `_write_lock`, отдельный RO WAL-пул `_ro_conn`, CRUD для чатов, сообщений, квот, медиа, игр, телеметрии и экзаменов. | **Критический** — единая точка хранения состояния. |
| `slavik_bot/memory_engine/engine.py` | 3 872 | Запись фактов/портретов, lock-free RO System 1 recall с RAM-кэшем ≤50ms и stale-while-revalidate, Eq.1/Eq.2 граф, федерация, System 2 и GDPR `forget_user`. | **Высокий** — влияет на точность контекста и latency каждого хода. |
| `slavik_bot/art_pipeline.py` | 2 433 | Подготовка промптов, работа с референсами, генерация артов и стикерпаков, фильтры безопасности и фоновая доставка (`trigger_kind="art_bg"`). | **Средний/Высокий** — чувствителен к формулировкам фильтров (регрессия `#744472`). |
| `slavik_bot/commands.py` | 2 382 | Все текстовые команды владельца и участников в Telegram. | **Средний** — пересекается с частью операций веб-панели. |
| `slavik_bot/llm.py` | 2 105 | Клиент OpenCode Go / CliProxy / Google GenAI / Fish Audio, адаптивный `reasoning_effort`, KV-cache affinity, Decision-1 (с CliProxy fallback), Vision, STT и safety-фильтры. | **Критический** — общая шина всех ИИ-вызовов. |

### Закрытые пакеты техдолга (v8.9 → v9.6)

1. **Декомпозиция `tools.py` (`v9.6`):** `tools.py` (`1 380` строк) теперь выступает компактным фасадом `ToolExecutor`, наследующим 7 миксинов (`ChatHistoryToolsMixin`, `WebSuiteToolsMixin`, `MediaSocialToolsMixin`, `SandboxBridgeToolsMixin`, `ToolDispatchMixin`, `MemoryAgencyToolsMixin`, `AnalyticsToolsMixin`) и опирающимся на `_shared.py`, `primitives.py`, `batch_helpers.py` и `schemas.py` (**50 инструментов**).
2. **Пакет корневых улучшений `v9.0`–`v9.5`:** закреплена Конституция разработки в `AGENTS.md`, удалён мёртвый `static/astryx/`, вынесены `time_parser.py`, `telemetry_charts.js`, `telemetry_exams.js`, `telemetry_reviewer.js`, введён Shadow Branch Benchmark Engine (**170 кейсов** с Omni-Gauntlet v2 и `artifact_qa.py`) и детерминированный экзамен расширен до **20/20** проверок.
3. **Усиление безопасности ReDoS и медиа (`v8.9`+):** защита `_validate_safe_regex` и `_REDOS_ADJACENT_WILDCARD_RE` переехала в `slavik_bot/tool_domains/_shared.py` и `slavik_bot/tool_domains/chat_history.py` (лимит длины 80 символов, запрет вложенных квантификаторов/backreferences, смежных wildcards и >3 неограниченных квантификаторов), а `MediaEgressGate` проверяет красные линии (CSAM/gore/extremism) даже в 18+ чатах с изоляцией кэша `:nsfw=1`.
4. **Два поколения веб-панели (оставшееся дублирование):** классические эндпоинты `/api/*` и inline-скрипт живут в `web_panel.py` + `web_ui.html`, тогда как Память 3.0 и Телеметрия работают на `/api/v2/*` (`panel/routers/*`) и ES-модулях (`static/panel/views/*`).

---

## 2. Матрица последствий изменений (Blast Radius) и жёсткие контракты тестов

```mermaid
flowchart LR
    subgraph HighRisk["Зона максимального blast radius"]
        DB["db.py (схема + WAL/RO)"]
        TG["tg_client.py (_generate_and_send_reply)"]
        LLM["llm.py (роутинг + effort + кэш)"]
        TOOLS["tools.py + tool_domains/* (50 тулов)"]
    end

    subgraph Guardrails["Жёсткие автоматические стражи в tests/"]
        AST["test_audit_fixes.py::test_h1_static_ast_signatures"]
        SRC["test_v78_perf_and_timeouts.py (inspect.getsource)"]
        EXM["benchmark_suite.py (20 инвариантов)"]
        V96["test_v96_speed_primitives_and_gauntlet.py"]
    end

    DB --> TG
    DB --> TOOLS
    LLM --> TG
    LLM --> TOOLS
    AST -.->|"Проверяет self.* (с учётом MRO миксинов) и кросс-сигнатуры"| HighRisk
    SRC -.->|"Проверяет таймауты, ro_sem и запрет _match_skill_hint"| TG
    EXM -.->|"Проверяет память, RO WAL, chat_sql, #msg_id, арт-фильтр, биллинг"| HighRisk
    V96 -.->|"Проверяет 50 тулов, WarmPool, батчинг, адаптивный effort и QA артефактов"| HighRisk
```

### Жёсткие тестовые контракты, о которых обязан знать каждый агент

1. **Статический AST-анализ сигнатур (`tests/test_audit_fixes.py::test_h1_static_ast_signatures`):**
   - Парсит AST всех `slavik_bot/*.py` и через `inspect.signature` проверяет каждый вызов `self.<method>()` (с учётом унаследованных методов миксинов через MRO) и кросс-модульный вызов на 18 ключевых атрибутах (`db`, `llm`, `sender`, `art`, `quotas`, `memory`, `sandbox`, `living`, `commands`, `fish`, `settings`, `bot`, `media_gate`, `vec_mem`, `games`, `skills_forge`, `sticker_pack`, `diag`).
   - **Ловушка:** вызов `@staticmethod` через экземпляр (а не через класс) ломает подсчёт `self` в AST-тесте.
2. **Инспекция исходного кода (`tests/test_v78_perf_and_timeouts.py`):**
   - Проверяет сохранение бюджетов (`DEFAULT_EXEC_TIMEOUT_SEC == 150.0`, `RPC_EXTRA_BUDGET_SEC == 360.0`, `MAX_RPC_PER_EXEC == 80`, `MAX_TURN_WALL_SEC == 600.0`) и наличие `ro_sem = asyncio.Semaphore(6)` и `base_to = 420.0 if item["fn"] == "python_repl" else 150.0` внутри `_generate_and_send_reply`.
   - **Конституционный запрет:** эффективность достигается батчингом, разогретой средой и новыми примитивами, но **никогда** за счёт урезания лимитов шагов/времени для ИИ.
3. **Контракты промпт-бюджета и схем (`tests/test_v80`, `tests/test_v76`, `tests/test_wave1_fixes.py`):**
   - `build_static_system_prompt(...)` с 12 стикерами и 18+ правилами обязан укладываться в `<= 18 500` символов (текущий максимум ~16.6k); все 50 схем в `TOOL_SCHEMAS` должны начинаться с `КОГДА:` и суммарно быть `< 33 000` байт; строка `"gemini-2.5-flash"` запрещена в `llm.py`.

---

## 3. Гипотезы и наблюдения

- **Снижение когнитивной нагрузки после разбиения `tools.py`:** вынос доменов в файлы по 200–1 950 строк позволил агентам читать любой инструмент целиком за один вызов без риска частичных правок. Следующие кандидаты по объёму — `tg_client.py` (4 354) и `db.py` (4 155).
- **Изоляция конкурентного чтения SQLite:** выделение RO WAL-пула (`Database._ro_conn` + `MemoryEngine._own_ro_conn`) сняло блокировку System 1 recall от фоновых записей (`p95 < 10ms` под нагрузкой в тестах), однако при росте числа чатов `db._write_lock` остаётся единой точкой сериализации записей.

---

## 4. Рекомендации по безопасному развитию (приоритеты)

| Приоритет | Направление | Конкретное действие | Ожидаемый эффект |
|---|---|---|---|
| **P1** | Декомпозиция `tg_client.py` и `db.py` | Разбить `db.py` на репозитории (`chats`, `messages`, `telemetry`, `evals`) и вынести вспомогательные контуры из `tg_client.py`, сохраняя инварианты `test_v78` и `test_h1`. | Поднятие архитектурного балла с `11.3` к `13.5+ / 15`. |
| **P2** | Миграция `web_ui.html` и классического `/api/*` | Постепенно перенести оставшиеся вкладки `web_ui.html` в `static/panel/views/*.js` и `panel/routers/`. | Устранение монолита 4 245 строк на фронтенде. |
| **P3** | Декомпозиция `llm.py` (`2 105` строк) | Вынести safety-гейты и TTS/STT-клиенты в отдельные адаптеры, оставив в `llm.py` чистый роутинг и fallback-цепочку. | Вывод `llm.py` ниже порога 2 000 строк. |
| **P3** | Регулярный прогон Omni-Gauntlet v2 + Экзамена 20/20 | После каждого релиза запускать `scripts/run_slavik_exam.py --save` и `scripts/run_shadow_bench.py run --suite gauntlet --save` с проверкой diff против предыдущего прогона. | Непрерывный контроль скорости, батчинга и регрессий. |

---

## Связанные страницы
- [Быстрый старт и карта документации Slavik Bot](../quickstart.md)
- [Глобальная архитектура и карта подсистем](../architecture/system-map.md)
- [Жизненный цикл хода Telegram и Speed Engine v9.6](../mechanisms/telegram-turn-lifecycle.md)
- [Агентные инструменты (50), батчинг, SandboxWarmPool и навыки](../mechanisms/tools-sandbox-and-skills.md)
- [Наблюдаемость, 6-фазный Waterfall, Экзамен 20/20, Shadow Bench (170) и ИИ-Оценщик](../mechanisms/observability-exams-and-ai-reviewer.md)
