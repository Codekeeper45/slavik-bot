---
type: "Справочник"
title: "Технический долг, архитектурные риски и управление развитием"
openwiki_generated: true
verified:
  - by: openwiki/0.9.0
    at: 2026-12-03T11:11:35.314Z
sources:
  - id: openwiki-source-8037e2358a2c4f9b2c722a11
    resource: repo://AGENTS.md
  - id: openwiki-source-0612ff143250c43ebbfbb3ba
    resource: repo://PRODUCT.md
  - id: openwiki-source-3c63c6b5722604aabe07fb0d
    resource: repo://slavik_bot/memory.py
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
generated: { by: "antigravity", at: "2026-12-03T11:11:35.314Z" }
---


# Технический долг, архитектурные риски и управление развитием

> **Зачем нужна эта страница:** проект вырос до **52 377 строк кода** в основном пакете, фронтенде и CLI-скриптах. Когда кодовая база растёт усилиями ИИ-агентов, главный риск — «тихое усложнение»: файлы разрастаются в монолиты, рядом со старыми механизмами вырастают новые, а неаккуратная правка в одном файле ломает скрытые контракты в другом. Эта страница даёт Owner карту рисков для контроля будущих изменений.

---

## 1. Подтверждённые факты: технический долг и зоны концентрации сложности

### Крупнейшие монолитные файлы

По фактическим замерам 11 файлов концентрируют **36 748 строк** — более половины всей кодовой базы:

| Файл | Строк | Что смешано внутри | Риск изменений |
|---|---:|---|---|
| `slavik_bot/tools.py` | 7 994 | Фасад `ToolExecutor` и исполнение поиска по чату, веба, медиа, игр, настроек, референсов, голоса. Схемы (`tool_domains/schemas.py`), аналитика (`tool_domains/analytics.py`) и агентная память (`tool_domains/memory_agency.py`) уже вынесены из монолита. | **Высокий** — дальнейшая декомпозиция должна сохранять фасадные методы `self.*` прямо на `ToolExecutor` из-за AST-стража. |
| `slavik_bot/web_ui.html` | 4 245 | Разметка всей админки, встроенные стили и inline-JavaScript классических вкладок рядом с подключением модулей `static/panel/`. | **Высокий** — трудно ревьюить и поддерживать без разбиения. |
| `slavik_bot/tg_client.py` | 4 258 | Приём событий Telethon, дедупликация, альбомы, Decision-1, сборка хода `_generate_and_send_reply`, валидация `#msg_id`, фидбек-реакции, песочница-симулятор и фоновые задачи. | **Критический** — главный оркестратор системы. |
| `slavik_bot/db.py` | 4 006 | Вся схема `SCHEMA_SQL`, список `MIGRATIONS`, CRUD для чатов, сообщений, квот, медиа, игр, аудита, телеметрии, биллинга, снапшотов, экзаменов и ИИ-ревью. | **Критический** — единая точка хранения всех данных. |
| `slavik_bot/memory_engine/engine.py` | 3 809 | Запись фактов/портретов с антидублем, System 1 recall с RAM-кэшем ≤50ms, агентные операции (`merge`/`resolve_loop`), Eq.1/Eq.2 граф, федерация чатов, System 2 консолидация и GDPR `forget_user`. | **Высокий** — влияет на качество контекста и задержку каждого ответа. |
| `slavik_bot/art_pipeline.py` | 2 433 | Подготовка промптов, работа с референсами, генерация артов и стикерпаков, фильтры и доставка (трейсы тегируются `trigger_kind="art_bg"`). | **Средний/Высокий** — чувствителен к формулировкам фильтров (пример: регрессия `#744472`). |
| `slavik_bot/commands.py` | 2 382 | Все текстовые команды владельца и пользователей в Telegram. | **Средний** — дублирует часть операций управления из веб-панели. |
| `slavik_bot/static/panel/views/telemetry.js` | 1 274 | Основной оркестратор экрана телеметрии; SVG-графики и ревьюер Antigravity вынесены в `telemetry_charts.js` и `telemetry_reviewer.js` с адаптивными CSS-токенами `--series-1..8`. | **Низкий/Средний** — сокращён с 2 023 до 1 274 строк. |
| `slavik_bot/llm.py` | 1 856 | Клиент OpenCode Go / CliProxy / Google GenAI / Fish Audio, fallback-цепочки, Decision-1, Vision, STT, генерация картинок и фильтры безопасности. | **Критический** — общая шина всех ИИ-вызовов. |
| `slavik_bot/memory.py` | 1 693 | Слой управления памятью: сжатие истории, рефлексия эпизодов, мост к `MemoryEngine` и наследие старых структур памяти. | **Высокий** — точка пересечения старой и новой памяти. |
| `slavik_bot/ref_engine.py` | 1 617 | Многоступенчатый поиск референсов и пиксель-судья против caption traps. | **Средний** — изолирован лучше, но плотно завязан на `media_vault` и `LLMClient`. |

### Подтверждённое дублирование и «остатки прошлых поколений»

1. **Два поколения веб-панели в одном приложении:** классические эндпоинты `/api/*` и большой inline-скрипт живут в `slavik_bot/web_panel.py` + `slavik_bot/web_ui.html`, тогда как Память 3.0 и Телеметрия выделены в модульные роутеры `/api/v2/*` (`slavik_bot/panel/routers/*.py`) и ES-модули (`slavik_bot/static/panel/views/*.js`).
2. **Наследие старой памяти рядом с Памятью 3.0:** `MemoryManager` (`slavik_bot/memory.py`) продолжает существовать как оркестратор сжатия истории и рефлексии поверх `MemoryEngine` (`slavik_bot/memory_engine/engine.py`), сохраняя часть совместимости со старыми путями и нормализацией имени владельца (`Owner`).
3. **Закрытый пакет корневых улучшений Slavik v9.0 (закреплён `AGENTS.md` и `tests/test_v90_root_cause_upgrades.py`):**
   - В `AGENTS.md` закреплена **Конституция разработки Slavik Bot** (запрет туннельных regex-костылей, приоритет расширения инструментов и среды, неприкосновенность характера и `spontaneous`, обязательность регрессионных тестов и обновления OpenWiki).
   - Архивация устаревшего `scripts/bootstrap_v50_portraits.py` → `scripts/archive/bootstrap_v50_portraits.py` и добавление единого скрипта сборки песочницы `scripts/build_sandbox.sh`.
   - Начата декомпозиция монолитов: выделены `slavik_bot/tool_domains/{schemas,analytics,memory_agency}.py` (сжатие `TOOL_SCHEMAS` с 31.4k до 23.9k симв.), `slavik_bot/time_parser.py` (вынесен из `diagnostics.py`, который сжался до 149 строк), а `telemetry.js` разбит с `telemetry_charts.js` и `telemetry_reviewer.js` и переведён на CSS-переменные `--series-1..8`.
   - Устранены корневые баги живого аудита: глобальные снапшоты (`chat_id=None`), структурный `_serialize_steps_json`, прямой Google GenAI STT с `is_stt_refusal`, RAM-кэш `recall_system1` ≤50ms и 1-шаговое агентное управление Памятью 3.0, `telemetry_scope` + `system`-префикс в `memory.py`, `chat_analytics` и SQLite-first + Delta Backfill истории.
4. **Два параллельных механизма «экзаменов»/eval-скриптов:** в `tests/` лежат старые eval-скрипты (`eval_golden.py`, `eval_slavik_arena.py`, `eval_slavik_finals.py`, `stress_test_all_tools_live.py`), а встроенный раннер `slavik_bot/benchmark_suite.py` + `scripts/run_slavik_exam.py` расширен до **16 детерминированных кейсов**.
5. **Недавно закрытый пакет P1-фиксов (закреплён `tests/test_v89_openwiki_p1_fixes.py`):**
   - удалён мёртвый каталог тем `slavik_bot/static/astryx/` (~292 КБ);
   - в `ToolExecutor._validate_safe_regex` (`tools.py:2669-2677`) лимит неограниченных квантификаторов согласован до 3 с добавлением защиты от смежных wildcards (`_REDOS_ADJACENT_WILDCARD_RE`), благодаря чему тест `tests/test_search_and_avatars.py::test_exact_and_regex` снова зелёный;
   - `MediaEgressGate.check_bytes()` / `ArtPipeline` теперь проверяют пиксели на красные линии (CSAM/gore/extremism) и в 18+ чатах с изоляцией кэша `:nsfw=1`;
   - все runtime-методы записи в `Database` (`db.py`) переведены под `_write_lock` (а `rotate_chat_auto_gallery`/`delete_media_item` — атомарно под `_vec_lock -> _write_lock`), убрана гонка `adjust_user_bonus`;
   - `verify_same_origin()` выровнен в `require_auth`, `/api/login` и `/api/logout` на все v1/v2 мутации;
   - обновлены устаревшие тексты справок `USER_HELP_TEXT`/`ADMIN_HELP_TEXT` в `commands.py`.

---

## 2. Матрица последствий изменений (Blast Radius) и жёсткие контракты тестов

```mermaid
flowchart LR
    subgraph HighRisk["Зона максимального blast radius"]
        DB["db.py (схема + блокировки)"]
        TG["tg_client.py (_generate_and_send_reply)"]
        LLM["llm.py (роутинг + фильтры)"]
        TOOLS["tools.py (ToolExecutor)"]
    end

    subgraph Guardrails["Жёсткие автоматические стражи в tests/"]
        AST["test_audit_fixes.py::test_h1_static_ast_signatures"]
        SRC["test_v78_perf_and_timeouts.py (inspect.getsource)"]
        EXM["benchmark_suite.py (16 инвариантов)"]
    end

    DB --> TG
    DB --> TOOLS
    LLM --> TG
    LLM --> TOOLS
    AST -.->|"Проверяет все self.* и кросс-модульные сигнатуры"| HighRisk
    SRC -.->|"Проверяет текст кода внутри _generate_and_send_reply"| TG
    EXM -.->|"Проверяет память, GDPR, #msg_id, арт-фильтр, биллинг"| HighRisk
```

### Жёсткие тестовые контракты, о которых обязан знать каждый агент

1. **Статический AST-анализ сигнатур (`tests/test_audit_fixes.py::test_h1_static_ast_signatures`):**
   - Парсит AST всех `slavik_bot/*.py` и через `inspect.signature` проверяет каждый вызов `self.<method>()` и кросс-модульный вызов на атрибутах `db`, `llm`, `sender`, `art`, `quotas`, `memory`, `sandbox`, `living`, `commands`, `fish`, `settings`, `bot`, `media_gate`, `vec_mem`, `games`, `skills_forge`, `sticker_pack`, `diag`.
   - **Важная ловушка:** вызов `@staticmethod` через экземпляр (например, `db._hydrate_turn_trace_row(r)` вместо `Database._hydrate_turn_trace_row(r)`) ломает этот AST-тест из-за подсчёта `self`.
2. **Инспекция исходного кода (`tests/test_v78_perf_and_timeouts.py::test_v78_raised_timeouts_and_config_defaults`):**
   - Читает исходный текст `SlavikUserbot._generate_and_send_reply` через `inspect.getsource(...)` и проверяет наличие строк `ro_sem = asyncio.Semaphore(6)` и `base_to = 420.0 if item["fn"] == "python_repl" else 150.0`, а также отсутствие удалённого regex-маршрутизатора `_match_skill_hint`.
   - **Последствие:** нельзя просто вынести тело `_generate_and_send_reply` во вспомогательный `_inner` без обновления или сохранения этих инвариантов.
3. **Запрет когнитивных keyword-regex эвристик (`PRODUCT.md`):**
   - В проекте зафиксировано продуктовое правило: семантические решения (рефлексия памяти, вклинивание в чат) принимаются ИИ-моделями из контекста, а не регулярными выражениями.
4. **Контракт совместимости тестовых заглушек:**
   - Тесты `test_v82`, `test_v83`, `test_v85` подставляют минимальные `SimpleNamespace` и stub-функции вместо реальных `System1Result` и `LLMClient.generate_image`; поэтому код в `tg_client.py` и `art_pipeline.py` должен читать необязательные атрибуты безопасно (`getattr`, проверка `isinstance(self.llm, LLMClient)`).

---

## 3. Гипотезы и наблюдения (не закреплены тестами, но важны для владельца)

- **Гипотеза о когнитивной нагрузке на ИИ-агентов:** файлы размером 3 500–8 800 строк (`tools.py`, `tg_client.py`, `web_ui.html`, `db.py`) выходят за комфортное окно чтения за один шаг, что повышает риск частичных/несогласованных правок агентами и появления «скрытого дублирования».
- **Гипотеза о росте нагрузки на единственный SQLite-файл:** при одновременном росте `messages`, `vec_index` (десятки тысяч float16-векторов), `model_usage_log` и `turn_traces` один `asyncio.Lock` (`_write_lock`) со временем может стать узким местом при пиковой активности нескольких чатов.
- **Наблюдение по незавершённым/эволюционным контурам:**
  - `SkillsForge` (`slavik_bot/skills_forge.py`) автоматически создаёт черновики навыков (`skill_drafts`), требующие ручного одобрения в админке.
  - В `telemetry.py` / `ai_reviews` замкнутый цикл **ИИ-Оценщика (Antigravity)** уже полностью реализован технически, но историческая база оценок на продакшене начнёт формироваться только после первых регулярных ревью-прогонов.

---

## 4. Рекомендации по упрощению и безопасному развитию (приоритеты)

| Приоритет | Направление | Конкретное действие | Ожидаемый эффект |
|---|---|---|---|
| **P1** | Продолжение декомпозиции `tools.py` и `tg_client.py` | Вынести оставшиеся домены из `tools.py` (веб-поиск, медиа/арт, история) в `slavik_bot/tool_domains/` (уже выделены `schemas.py`, `analytics.py`, `memory_agency.py`), сохраняя фасадные методы на `ToolExecutor` под `test_h1_static_ast_signatures`. | Дальнейшее снижение blast radius и стоимости контекста для ИИ-агентов. |
| **P2** | Миграция классического `/api/*` и `web_ui.html` | Постепенно перенести оставшиеся классические вкладки `web_ui.html` на ES-модули `static/panel/views/*.js` и роутеры `panel/routers/` (по образцу уже разбитого `telemetry.js` + `telemetry_charts.js` + `telemetry_reviewer.js`). | Единый модульный стиль во всей админ-панели. |
| **P3** | Завершение отказа от legacy-обёртки памяти | Провести аудит `memory.py` и оставить там только оркестрацию System 2 / сжатия, окончательно убрав дублирующие legacy-пути. | Проще отлаживать память и предсказывать её поведение. |
| **P3** | Регулярный ритм качества | После каждого крупного обновления прогонять `scripts/run_slavik_exam.py --save` (16 кейсов) и проводить ревью через **ИИ-Оценщика (Antigravity)**, сверяя Авто-Индекс и AI-Score. | Непрерывный контроль «тихой нерациональности» агента. |

---

## Связанные страницы
- [Быстрый старт и карта документации Slavik Bot](../quickstart.md)
- [Глобальная архитектура и карта подсистем](../architecture/system-map.md)
- [Жизненный цикл сообщения и хода агента](../mechanisms/telegram-turn-lifecycle.md)
- [Память 3.0, ассоциативный граф и гибридный поиск](../mechanisms/memory-3-and-graph.md)
- [Инструменты агента, Docker-песочница и навыки](../mechanisms/tools-sandbox-and-skills.md)
- [Веб-панель управления и REST API](../reference/web-panel-and-api.md)
- [База данных SQLite, миграции и управление состоянием](../reference/database-and-state.md)
