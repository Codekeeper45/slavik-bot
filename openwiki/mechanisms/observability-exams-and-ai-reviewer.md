---
type: "Механизм"
title: "Телеметрия, биллинг моделей, «Экзамен Славика» и ИИ-Оценщик"
description: "Сквозная система наблюдаемости v8.7–v9.0: telemetry_scope и gzip-JSONL, учёт токенов и стоимости ₽/$, формула Slavik Index по 6 подсистемам (без шума фоновых артов и с глобальными снапшотами), детектор нерациональности с кэш-калибровкой, сценарный «Экзамен Славика» (16 det + 6 live) и замкнутый цикл ИИ-Оценщика (Antigravity)."
tags:
  - telemetry
  - observability
  - billing
  - benchmark
  - ai-reviewer
  - diagnostics
verified:
  - by: openwiki/0.9.0
    at: 2026-12-03T12:23:50.515Z
sources:
  - id: openwiki-source-8610a9e6344cc53b9dbe4b92
    resource: repo://scripts/ai_review_cli.py
  - id: openwiki-source-2f38195307cd9aaac1f44bd6
    resource: repo://scripts/run_slavik_exam.py
  - id: openwiki-source-483f588e5f424fc9865733e2
    resource: repo://slavik_bot/benchmark_suite.py
  - id: openwiki-source-2cc2d0c7e0978fbfc81bad3a
    resource: repo://slavik_bot/db.py
  - id: openwiki-source-10618a45252c66df7d6f04e2
    resource: repo://slavik_bot/diagnostics.py
  - id: openwiki-source-2eb541d46bb544ba6f513638
    resource: repo://slavik_bot/evolution_scoring.py
  - id: openwiki-source-9ca2e5239d29a1df97a4f3bc
    resource: repo://slavik_bot/main.py
  - id: openwiki-source-86ded913ea398d770e1ad6b0
    resource: repo://slavik_bot/panel/routers/telemetry.py
  - id: openwiki-source-bce097d3435748dcfa62518b
    resource: repo://slavik_bot/pricing.py
  - id: openwiki-source-3a6861cf875c94ce09a1c014
    resource: repo://slavik_bot/static/panel/views/telemetry_reviewer.js
  - id: openwiki-source-c931d4e63a59c66a03d40b2a
    resource: repo://slavik_bot/telemetry_analytics.py
  - id: openwiki-source-19974d201beaa2d963c6e1d7
    resource: repo://slavik_bot/telemetry.py
  - id: openwiki-source-59dba44789b6244b32f4392a
    resource: repo://slavik_bot/time_parser.py
generated: { by: "antigravity", at: "2026-12-03T12:23:50.515Z" }
---

# Телеметрия, биллинг моделей, «Экзамен Славика» и ИИ-Оценщик

> **Аналогия:** представь бортовой самописец самолёта, к которому подключили счётчик топлива, стенд предполётных проверок и опытного инструктора-разборщика. **Телеметрия (`telemetry.py`)** фиксирует каждое движение руля и каждое решение. **Биллинг (`pricing.py`)** считает реальный расход токенов и рублей по каждой модели и подсистеме. **Детектор нерациональности** замечает случаи, когда бот *формально не ошибся*, но потратил 35 000 токенов и трижды вызвал один и тот же поиск. **«Экзамен Славика» (`benchmark_suite.py`)** прогоняет воспроизводимые сценарии после каждого обновления, а **ИИ-Оценщик (Antigravity)** разбирает накопленные логи качественно и сохраняет вердикт прямо в историю трендов.

---

## Замкнутый цикл наблюдаемости, экзамена и ИИ-оценки

```mermaid
flowchart TB
    TURN["Живой ход Славика (telemetry_scope: turn_id, chat_id, user_id, msg_id)"] --> TEL["SlavikTelemetry (gzip JSONL + ring 1500 + journald)"]
    TURN --> DIAG["DiagnosticsMonitor (turn_traces + DM алерты Owner)"]
    LLM["LLMClient._dispatch_usage()"] --> USAGE[("model_usage_log (токены, кэш, ₽/$)")]
    TURN --> ANOM["evaluate_turn_anomalies() (флаги + anomaly_score 0..100)"]
    ANOM --> TRACES[("turn_traces + decision_log + chat_feedback")]

    TEL --> BENCH["compute_benchmark_payload() (Slavik Index по 6 подсистемам)"]
    TRACES --> BENCH
    USAGE --> BENCH

    MAIN["main.py maintenance_loop (старт + каждый час, chat_id=None)"] --> SNAP["take_benchmark_snapshot() → benchmark_snapshots"]
    BENCH --> SNAP
    EXAM["«Экзамен Славика» (benchmark_suite.py: 16 det + 6 live)"] --> EVALDB[("eval_runs + eval_cases")]

    TRACES --> WM{"Watermark: ≥25 ходов или ≥6 аномалий?"}
    WM -->|"да (баннер в панели + DM)"| PACK["build_review_pack() (аномалии + выборка обычных + пограничные Decision-1)"]
    PACK --> AG["ИИ-Оценщик (Antigravity через ai_review_cli.py / Web Panel)"]
    AG -->|"save_ai_review + snapshot"| REVDB[("ai_reviews + точка на графике тренда")]
    REVDB -.->|"выводы, фиксы промптов и кода"| TURN
```

---

## Слой 1: Сквозная телеметрия (`slavik_bot/telemetry.py`)

### Зачем нужен `telemetry_scope`
Один ответ Славика проходит через `tg_client`, `MemoryEngine`, `LLMClient`, `ToolExecutor`, `RefEngine` и `AntiBanSender`. Чтобы не прокидывать `turn_id` параметром в сотню функций, `telemetry.py:38-88` использует `contextvars` (`_CV_TURN_ID`, `_CV_CHAT_ID`, `_CV_USER_ID`, `_CV_MSG_ID`). Любой глубокий вызов `emit_event(...)` или `_dispatch_usage(...)` автоматически склеивается с активным ходом.

### Куда пишутся события и как защищены секреты
1. **Диск (`data/logs/slavik_events.jsonl`):** `_GzipRotatingFileHandler` держит активный файл до **25 МБ** и до **10 сжатых архивов** `*.gz` (экономия ~85–90% места).
2. **Память:** потокобезопасный кольцевой буфер `deque(maxlen=1500)` для мгновенной ленты в Web Panel.
3. **Лог сервиса (`journalctl`):** компактные однострочные теги `[STATE]` (переходы состояния: `turn_start`, `turn_end`, `trigger_eval`, `quota_check`, `turn_context_snapshot`) и `[ACTION]` (инструменты, память, LLM).
4. **Автоматическое редактирование секретов (`_REDACT_PATTERNS` + `_sanitize_obj`):** до записи на диск вырезаются `Bearer ...`, `?key=...`, ключи `AIza...`, `sk-...`, `tvly-...` и значения словарных ключей `api_key`, `secret`, `password`, `authorization`, `token` и т.п.
5. **Версионирование (`get_bot_version`):** кэширует короткий git SHA (`git rev-parse --short HEAD` или `SLAVIK_VERSION`), которым помечаются трейсы, снапшоты, прогоны экзамена и ревью.

---

## Слой 2: Универсальный биллинг и детектор «нерациональности без ошибок» (`slavik_bot/pricing.py`)

### Учёт токенов и стоимости (`estimate_usage_cost`)
- `DEFAULT_MODEL_PRICING` хранит тарифы USD за 1 млн токенов (`in`, `cached_in`, `out`) и `per_image` для генерации артов, а курс по умолчанию — `DEFAULT_USD_TO_RUB = 95.0`.
- Тарифы и курс редактируются на лету через настройку `pricing_config_json` в админ-панели (`merge_pricing_config`).
- `_lookup_model_rate` ищет точное совпадение, затем совпадение по семейству подстроки, затем эвристику по классу модели (`embed`, `decision`/`lite`, `image`, `flash`, `pro`/`sol`).
- Каждый вызов `LLMClient` автоматически маршрутизируется в `model_usage_log` с определением подсистемы через `infer_subsystem_from_session()` (`main_llm`, `decision_1`, `chunk_scout`, `vision`, `image_safety`, `embeddings`, `memory_s2`, `art`, `audio`, `tts`, `skills`).

### Почему статистики ошибок недостаточно: `evaluate_turn_anomalies()`
Агент может завершать ходы со статусом `ok=True`, но сжигать токены впустую (например, делать 3 одинаковых веб-поиска и отвечать 2 словами). `evaluate_turn_anomalies()` (`pricing.py:208-318`) выставляет флаги, считает `effective_tokens` и итоговый `anomaly_score` (`0..100`, порог попадания в обзор ИИ-Оценщика — **`>= 20`**):

| Флаг аномалии | Условие срабатывания | Штраф к `anomaly_score` | Что выявляет |
| :--- | :--- | :--- | :--- |
| `error` | Непустое поле `error` | `+35` | Жёсткий сбой хода |
| `tool_error` | `tool_errors_count > 0` | `+15` (1 ошибка) / `+25` (`>=2`) | Сбои инструментов |
| `duplicate_tool_call` | Повторение нормализованной сигнатуры `fn:args` внутри одного хода (`normalize_tool_signature`) | `+22..+35` | Зацикливание на одинаковых запросах |
| `high_steps` | `llm_rounds >= 4` или `tool_calls_count >= 5` | `+15` / `+25` | Чрезмерно длинная цепочка шагов |
| `token_burn` | Считается по кэш-калиброванному `effective_tokens = (prompt - cached) + int(cached * 0.12) + completion`: `>= 25 000` (или `>= 15 000` при коротком ответе `< 240` симв. без медиа/голоса) — чтобы длинные кэшированные промпты с высоким KV-cache hit не давали ложных срабатываний | `+20` / `+30` | Реальный перерасход некэшированных токенов ради короткой реплики |
| `slow_turn` | `total_ms >= 45 000` (для тяжёлых тулов из `_HEAVY_LATENCY_TOOLS`: `python_repl`, `generate_art`, `find_chat_references`, `video_to_meme`, `get_chat_digest` и др.) или `>= 20 000` (для обычных) | `+15` / `+25` | Деградация скорости ответа |
| `cache_drop` | `llm_rounds >= 2`, `prompt_tokens >= 6 000` и `cache_hit < 25%` | `+15` | Поломка KV-кэша между раундами |
| `grounding_retry` | Сработал повтор генерации из-за нарушения фактологии | `+20` | Попытка модели сгаллюцинировать |
| `broken_link` | Перехвачены битые/удалённые `#msg_id` ссылки | `+15` | Несуществующие ссылки в ответе |
| `wasted_autonomy` | Автономный ход (`context_ai`/`spontaneous`) закончился `silent_opt_out` | `+15` | Вклинивание запущено зря (лишний вызов LLM) |
| `heavy_tools_short_reply` | `>= 3` вызовов тулов, ответ `< 120` симв. без медиа и ошибок | `+15` | Тяжёлая работа без соразмерного результата |

### Структурная сериализация шагов (`_serialize_steps_json`)
При записи `turn_traces.steps_json` (`db.py:602`) вместо слепой обрезки строки `[:24000]`, которая раньше рвала JSON на длинных трейсах, используется структурный `_serialize_steps_json(steps, max_chars=24000)`: он компактно урезает крупные `args_obj`/`args`/`out` до сериализации и гарантирует 100% валидный JSON для разбора в Web Panel и ИИ-Оценщике.

---

## Слой 3: Формула Slavik Index и исторические снапшоты (`slavik_bot/telemetry_analytics.py`)

`compute_benchmark_payload(db, chat_id, hours)` рассчитывает сводный **Slavik Index (`0..100`)** и буквенную оценку (`S >= 92`, `A >= 82`, `B >= 70`, `C >= 55`, `D < 55`) как взвешенное среднее активных подсистем (если по подсистеме нет сэмплов за окно, её вес перераспределяется между активными):

| Подсистема | Вес | Из чего складывается балл (`0..100`) |
| :--- | :--- | :--- |
| **1. Ядро и LLM (`core_llm`)** | `0.22` | `0.45 * успешность_ходов + 0.25 * (cache_hit / 65%) + 0.20 * скорость_p50 (<=4.5s) + 0.10 * отсутствие_fallback` |
| **2. Память и Граф (`memory_graph`)** | `0.20` | `0.30 * скорость_p95 (<=50ms) + 0.20 * без_таймаутов + 0.25 * hit_rate (цель 60%) + 0.25 * здоровье_графа` |
| **3. Инструменты и Ссылки (`tools_grounding`)** | `0.20` | `0.60 * успешность_тулов + 0.25 * целостность_#msg_id_ссылок + 0.15 * чистота_grounding` |
| **4. Decision-1 и Автономность (`decision_engine`)** | `0.18` | `0.35 * доступность_API + 0.20 * задержка (<=1.2s) + 0.45 * вовлечённость_автономных_ходов (минус штраф за [SILENT])` |
| **5. Живой отклик чата (`chat_experience`)** | `0.12` | `0.50 * позитив/(позитив+негатив) + 0.50 * баланс_(реакции+реплаи)_против_(негатив+2*самоудаления)` |
| **6. Вектор, Рефы и Арт (`visual_search`)** | `0.08` | Среднее по активным: `vector_hit_rate / 70%`, `art_ok_rate`, `ref_exact_match_rate`, `safety_checks` |

### Как строятся тренд версий (`evolution_scoring.py`) и живые замеры
- **Версионная эволюция и 5-осевой скоринг (`slavik_bot/evolution_scoring.py:1-286`):** `compute_evolution_payload()` строит кривую развития Славика по реальным git-вехам от `v2.1` до `v9.0` (цель `v10.0 · 100`) по 5 осям с суммарным весом `100`: `Возможности (/22)`, `Архитектура (/20)`, `Память / Поиск (/20)`, `Надёжность (/20)` и `Эффективность (/18)`. Текущий релиз динамически модулируется результатами последнего «Экзамена Славика», живыми ошибками, `cache_hit`, `recall p95` и свежим ИИ-ревью.
- **Живые снапшоты (`telemetry_analytics.py` + `panel/routers/telemetry.py:290-335`):** в `compute_benchmark_payload()` и `take_benchmark_snapshot()` значение `chat_id == 0` нормализуется в `None` (глобальный срез), фоновые `art_bg`/нулевые image-трейсы исключены из `core_llm`, а `GET /api/v2/telemetry/snapshots` отфильтровывает артефакты с `turns_count == 0` при наличии живых замеров и отдаёт `evolution` в одном ответе.
- `take_benchmark_snapshot()` возвращает `turns_count` в сводке, а в `slavik_bot/main.py` (`L30-L55`) фоновый `maintenance_loop` (тик каждые 15 минут) явно вызывает `take_benchmark_snapshot(bot.db, chat_id=None, ...)`:
  1. При старте бота (если сменился `bot_version` или прошло `>= 30` минут с последнего снапшота — пометка `boot:<sha>`).
  2. Каждый час (`tick % 4 == 0`, пометка `hourly`), параллельно вызывая `db.prune_old_records()`.
  3. После каждого вердикта ИИ-Оценщика (`note="ai_review#<id>"`, с записью `ai_review_score` рядом с автоматическим `overall_index`).

---

## Слой 4: «Экзамен Славика» (`slavik_bot/benchmark_suite.py` + `scripts/run_slavik_exam.py`)

Автоматический набор регрессионных сценариев, который можно запускать после любого обновления из Web Panel или CLI **без побочных эффектов для живых чатов Telegram**:

1. **Режим `deterministic` (по умолчанию, 16 сценариев, 0 токенов, ~0.2–2с):**
   - Поднимает чистую временную `SQLite` БД (`tempfile.TemporaryDirectory`) и проверяет: точность `recall_system1` среди 12 шумовых записей; SLA задержки `<= 50 мс`; перезапись факта по `slot_key` (`superseded_by_id`); наличие активных рёбер графа; полную GDPR-очистку `forget_user` во всех таблицах включая `turn_traces`, `decision_log`, `chat_feedback` и `model_usage_log`; валидацию живых и выдуманных `#msg_id` (регрессия Toster `#744071`) и защиту код-блоков; регрессию NSFW-фильтра на `EXPLICIT REFERENCE USAGE DIRECTIVES` (Toster `#744472`), блокировку публичного NSFW и универсальных красных линий; безопасность классификатора read-only тулов; срабатывание и отсутствие ложных флагов в `evaluate_turn_anomalies`; математику `estimate_usage_cost`; а также кейсы v9.0 (#15 — дедупликация памяти, `merge` и `resolve_loop`; #16 — валидность `_serialize_steps_json`, очистка пустых бэктиков и анти-дубль подписей к медиа).
2. **Режим `live` (`--live`, 16 + 6 сценариев):**
   - Дополнительно вызывает `LLMClient` и `gemini-decision-1` в песочнице: краткость на тривиальном вопросе (`17 * 23`), честный отказ без выдумки `#msg_id`, живой стиль без ИИ-слопа (`_SLOP_MARKERS_RE`), точность ответа по контексту памяти, позитивную и негативную калибровку `Decision-1`.

---

## Слой 5: Замкнутый цикл ИИ-Оценщика (Antigravity) и самодиагностика

### Как работает цикл ИИ-Оценщика
1. **Watermark и триггер (`db.get_ai_reviewer_status`):** хранит `to_trace_id` последнего сохранённого ревью в `ai_reviews`. По умолчанию просит позвать оценщика, когда после watermark накопилось **`>= 25` новых ходов** (`ai_review_threshold_turns`) или **`>= 6` аномалий** (`ai_review_threshold_anomalies`). В Web Panel загорается баннер, а при `ai_review_dm_enabled=1` может уйти уведомление владельцу.
2. **Сборка досье (`build_review_pack` + `format_review_pack_markdown`):** формирует компактный отчёт из самых подозрительных ходов (отсортированных по `anomaly_score`), стратифицированной выборки чистых ходов (автономные, с тулами, прямые — чтобы ловить «тихую нерациональность»), откликов чата, сводки расходов и 12 пограничных решений `Decision-1` (`score` в диапазоне `0.45..0.82`).
3. **Запуск и сохранение вердикта (`scripts/ai_review_cli.py`):**
   - `python3 scripts/ai_review_cli.py status` — проверить накопленный буфер;
   - `python3 scripts/ai_review_cli.py pack --format md` — выгрузить досье для Antigravity;
   - `python3 scripts/ai_review_cli.py submit --file review.json` — сохранить оценки (`overall_score`, `scores`, `findings`) в `ai_reviews` и сразу зафиксировать точку на графике трендов. В интерфейсе админ-панели (`telemetry_reviewer.js`) секция «План улучшений» убрана — панель сфокусирована строго на тренде, скоринге и разборе конкретных ходов.
4. **Офлайн-отчёт (`scripts/analyze_behavior.py`):** позволяет локально разобрать окно часов или один `turn_id` по связке `slavik.db` + `slavik_events.jsonl` (включая `.gz` архивы).

### Самодиагностика (`slavik_bot/diagnostics.py`) и парсер расписаний (`slavik_bot/time_parser.py`)
- **`DiagnosticsMonitor` (`diagnostics.py:20-149`):** считает скользящие ошибки LLM, песочницы и блоки безопасности за последний час; при **3 подряд** ошибках LLM или **3 ошибках Docker-песочницы за 15 минут** шлёт владельцу DM-алерт с защитой от спама (кулдаун **30 минут** на ключ).
- **`parse_natural_when` / `compute_next_recurrence` (`time_parser.py:25-161`):** в v9.0 парсер русских выражений времени в `UTC+5` для напоминаний (`через 45 минут`, `завтра в 10:00`, `по будням в 09:30` и т.д.) вынесен из `diagnostics.py` в отдельный модуль `slavik_bot/time_parser.py` (в `diagnostics.py` оставлен совместимый реэкспорт).

---

## Связи с другими подсистемами и последствия изменений

| Связанная страница | Характер связи | Последствия изменений |
| :--- | :--- | :--- |
| [Жизненный цикл хода в Telegram](./telegram-turn-lifecycle.md) | Оборачивает каждый ход в `telemetry_scope`, замеряет `recall_ms`/`llm_ms`/`tools_ms`, вызывает `evaluate_turn_anomalies()` и `DiagnosticsMonitor.record_turn_trace()`. | Любой пропуск обёртки `telemetry_scope` разорвёт корреляцию событий по `turn_id`. |
| [Веб-панель и API](../reference/web-panel-and-api.md) | Роутер `panel/routers/telemetry.py` и модульный фронтенд `static/panel/views/telemetry.js` (+ `telemetry_charts.js`, `telemetry_reviewer.js`) отображают все графики, расходы, экзамен и ревью ИИ-Оценщика. | Изменение ключей в ответе `compute_benchmark_payload()` или `build_review_pack()` сломает графики и карточки во вкладке «Телеметрия». |
| [База данных, схемы и состояние](../reference/database-and-state.md) | Таблицы `turn_traces`, `decision_log`, `chat_feedback`, `model_usage_log`, `benchmark_snapshots`, `eval_runs`, `eval_cases`, `ai_reviews`. | `forget_user()` обязан чистить `turn_traces`, `decision_log`, `chat_feedback` и `model_usage_log` (это проверяется кейсом #5 «Экзамена Славика»). |
| [Техдолг, риски и дорожная карта](../governance/tech-debt-risks-and-roadmap.md) | Фиксирует закрытие техдолга по разделению `diagnostics.py`/`time_parser.py` и декомпозиции `telemetry.js`, а также актуальные риски v9.0. | — |
| [Глобальная архитектура и карта подсистем](../architecture/system-map.md) | Показывает контур наблюдаемости как сквозной слой поверх всех подсистем. | — |

---

## Подтверждённые факты, наблюдения и рекомендации

### Подтверждённые факты
- `telemetry_analytics.py` специально не импортирует FastAPI, чтобы один и тот же код расчёта индекса и ревью-пака использовали `main.py`, веб-роутер и `scripts/ai_review_cli.py`.
- По умолчанию `ai_review_threshold_turns = 25`, `ai_review_threshold_anomalies = 6`, а порог аномалии для хода — `anomaly_score >= 20`.
- Все 16 детерминированных сценариев `benchmark_suite.py` выполняются в изолированной временной БД и не тратят токены.
- В v9.0 парсер расписаний вынесен в `slavik_bot/time_parser.py` (сохраняя реэкспорт в `diagnostics.py`), а сериализация `turn_traces.steps_json` переведена на структурный `_serialize_steps_json`.

### Наблюдения и техдолг
- `DEFAULT_MODEL_PRICING` (`pricing.py:16-45`) включает тарифы для `gpt-image-1` и Gemini image-моделей, но для текущей дефолтной `gpt-image-2.6` (из `config.py:57`) точного ключа нет — цена подбирается через fallback-эвристику `"image" in ml` (`per_image: 0.04`).

### Рекомендации
- После каждого заметного изменения промптов, памяти или инструментов прогоняй `python3 scripts/run_slavik_exam.py --save` (и периодически `--live --save`), чтобы на графике тренда была видна объективная реакция на новый `bot_version`.
- Когда на дашборде загорается плашка ИИ-Оценщика, запускай цикл `ai_review_cli.py pack` → анализ в Antigravity → `ai_review_cli.py submit`, чтобы качественная оценка фиксировалась рядом с автоматическим Slavik Index.
