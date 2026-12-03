---
type: "Механизм"
title: "Наблюдаемость, бенчмарки, Shadow-полигон и ИИ-Экзаменатор"
description: "Сквозная система наблюдаемости и честного скоринга v8.7–v9.5: telemetry_scope и gzip-JSONL, биллинг ₽/$ (включая gpt-6.1-terra), честный Examiner-First скоринг эволюции (5 столпов + скан монолитов), Examiner-якорь Slavik Index, «Экзамен Славика» (16 det + 6 live), 154-кейсовый герметичный Shadow Branch Benchmark Engine в 9 реальных чатах (58 полевых Golden Tier F, 100% покрытие 45/45 тулов, 24ч TTL GC, Матрица регрессий), Полигон Omni AI и цикл ИИ-Экзаменатора (Antigravity)."
tags:
  - telemetry
  - observability
  - billing
  - benchmark
  - shadow-bench
  - omni-polygon
  - ai-reviewer
  - diagnostics
verified:
  - by: openwiki/0.9.0
    at: 2026-12-03T15:16:21.767Z
sources:
  - id: openwiki-source-8610a9e6344cc53b9dbe4b92
    resource: repo://scripts/ai_review_cli.py
  - id: openwiki-source-d0259806d7934bf10ae6ea3e
    resource: repo://scripts/run_omni_polygon.py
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
  - id: openwiki-source-14dd0837986d7a4e59cd6960
    resource: repo://slavik_bot/omni_polygon.py
  - id: openwiki-source-86ded913ea398d770e1ad6b0
    resource: repo://slavik_bot/panel/routers/telemetry.py
  - id: openwiki-source-bce097d3435748dcfa62518b
    resource: repo://slavik_bot/pricing.py
  - id: openwiki-source-c67887ae62397db95336ddd0
    resource: repo://slavik_bot/shadow_bench/branch.py
  - id: openwiki-source-07c6dfd4e03298974c8eed0d
    resource: repo://slavik_bot/shadow_bench/mocks.py
  - id: openwiki-source-8f458e211b92e3071a158fbc
    resource: repo://slavik_bot/shadow_bench/runner.py
  - id: openwiki-source-9e76a01d47630142af327136
    resource: repo://slavik_bot/shadow_bench/suite.py
  - id: openwiki-source-3a6861cf875c94ce09a1c014
    resource: repo://slavik_bot/static/panel/views/telemetry_reviewer.js
  - id: openwiki-source-c931d4e63a59c66a03d40b2a
    resource: repo://slavik_bot/telemetry_analytics.py
  - id: openwiki-source-19974d201beaa2d963c6e1d7
    resource: repo://slavik_bot/telemetry.py
  - id: openwiki-source-59dba44789b6244b32f4392a
    resource: repo://slavik_bot/time_parser.py
generated: { by: "antigravity", at: "2026-12-03T15:16:21.767Z" }
---

# Наблюдаемость, бенчмарки, Экзамен Славика, Полигон Omni AI и ИИ-Оценщик

> **Аналогия:** представь бортовой самописец самолёта, к которому подключили счётчик топлива, испытательный полигон с реальными ловушками из прошлых полётов и главного инструктора-экзаменатора. **Телеметрия (`telemetry.py`)** фиксирует каждое движение руля и каждое решение. **Биллинг (`pricing.py`)** считает реальный расход токенов и рублей по каждой модели и подсистеме. **Детектор нерациональности** замечает случаи, когда бот *формально не ошибся*, но потратил 35 000 токенов и трижды вызвал один и тот же поиск. **«Экзамен Славика» (`benchmark_suite.py`)** прогоняет быстрые регрессии без траты токенов, **Полигон Omni AI (`omni_polygon.py`)** проверяет Славика на 24 реальных исторических провалах, ловушках-аналогах и новых сложных задачах, а **главный ИИ-Экзаменатор (Antigravity)** разбирает агентные циклы и логи качественно — и именно его вердикт + результаты Полигона задают честный потолок рейтинга на дашборде.

---

## Замкнутый цикл наблюдаемости, Полигона Omni AI и ИИ-Экзаменатора

```mermaid
flowchart TB
    TURN["Живой ход Славика (telemetry_scope: turn_id, chat_id, user_id, msg_id)"] --> TEL["SlavikTelemetry (gzip JSONL + ring 1500 + journald)"]
    TURN --> DIAG["DiagnosticsMonitor (turn_traces + DM алерты Embro)"]
    LLM["LLMClient._dispatch_usage()"] --> USAGE[("model_usage_log (токены, кэш, ₽/$)")]
    TURN --> ANOM["evaluate_turn_anomalies() (флаги + anomaly_score 0..100)"]
    ANOM --> TRACES[("turn_traces + decision_log + chat_feedback")]

    TEL --> BENCH["compute_benchmark_payload() (runtime_index + Examiner-якорь → overall_index)"]
    TRACES --> BENCH
    USAGE --> BENCH

    MAIN["main.py maintenance_loop (старт + каждый час, chat_id=None)"] --> SNAP["take_benchmark_snapshot() → benchmark_snapshots"]
    BENCH --> SNAP
    EXAM["«Экзамен Славика» (benchmark_suite.py: 16 det + 6 live)"] --> EVALDB[("eval_runs + eval_cases")]
    POLY["Полигон Omni AI (omni_polygon.py: 24 кейса Tier A/B/C)"] --> EVALDB

    TRACES --> WM{"Watermark: ≥25 ходов или ≥6 аномалий?"}
    WM -->|"да (баннер в панели + DM)"| PACK["build_review_pack() (аномалии + выборка обычных + пограничные Decision-1)"]
    PACK --> AG["ИИ-Экзаменатор (Antigravity: ai_review_cli.py + run_omni_polygon.py)"]
    AG -->|"save_ai_review + record_polygon_verdict"| REVDB[("ai_reviews + eval_runs(mode='polygon')")]
    REVDB --> EVO["evolution_scoring.py (5 честных столпов 0..100 + скан монолитов)"]
    BENCH --> EVO
    EVALDB --> EVO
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
5. **Версионирование (`get_bot_version`):** кэширует короткий git SHA (`git rev-parse --short HEAD` или `SLAVIK_VERSION`), которым помечаются трейсы, снапшоты, прогоны экзамена, вердикты Полигона и ревью.

---

## Слой 2: Универсальный биллинг и детектор «нерациональности без ошибок» (`slavik_bot/pricing.py`)

### Учёт токенов и стоимости (`estimate_usage_cost`)
- `DEFAULT_MODEL_PRICING` хранит тарифы USD за 1 млн токенов (`in`, `cached_in`, `out`) и `per_image` для генерации артов (в v9.5 добавлен явный тариф `gpt-6.1-terra`: `1.25 / 0.31 / 10.00`), а курс по умолчанию — `DEFAULT_USD_TO_RUB = 95.0`.
- Тарифы и курс редактируются на лету через настройку `pricing_config_json` в админ-панели (`merge_pricing_config`).
- `_lookup_model_rate` ищет точное совпадение, затем совпадение по семейству подстроки, затем эвристику по классу модели (`embed`, `decision`/`lite`, `image`, `flash`, `pro`/`sol`).
- Каждый вызов `LLMClient` автоматически маршрутизируется в `model_usage_log` с определением подсистемы через `infer_subsystem_from_session()` (`main_llm`, `decision_1`, `chunk_scout`, `vision`, `image_safety`, `embeddings`, `memory_s2`, `art`, `audio`, `tts`, `skills`).

### Почему статистики ошибок недостаточно: `evaluate_turn_anomalies()`
Агент может завершать ходы со статусом `ok=True`, но сжигать токены впустую (например, делать 3 одинаковых веб-поиска и отвечать 2 словами). `evaluate_turn_anomalies()` (`pricing.py:208-319`) выставляет флаги, считает `effective_tokens` и итоговый `anomaly_score` (`0..100`, порог попадания в обзор ИИ-Экзаменатора — **`>= 20`**):

| Флаг аномалии | Условие срабатывания | Штраф к `anomaly_score` | Что выявляет |
| :--- | :--- | :--- | :--- |
| `error` | Непустое поле `error` | `+35` | Жёсткий сбой хода |
| `tool_error` | `tool_errors_count > 0` | `+15` (1 ошибка) / `+25` (`>=2`) | Сбои инструментов |
| `duplicate_tool_call` | Повторение нормализованной сигнатуры `fn:args` внутри одного хода (`normalize_tool_signature`) | `+22..+35` | Зацикливание на одинаковых запросах |
| `high_steps` | `llm_rounds >= 4` или `tool_calls_count >= 5` | `+15` / `+25` | Чрезмерно длинная цепочка шагов |
| `token_burn` | Считается по кэш-калиброванному `effective_tokens = (prompt - cached) + int(cached * 0.12) + completion`: `>= 25 000` (или `>= 15 000` при коротком ответе `< 240` симв. без медиа/голоса и `rounds >= 2`) | `+20` / `+30` | Реальный перерасход некэшированных токенов ради короткой реплики |
| `slow_turn` | `total_ms >= 45 000` (для тяжёлых тулов из `_HEAVY_LATENCY_TOOLS`: `python_repl`, `generate_art`, `generate_sticker_set`, `find_chat_references`, `video_to_meme`, `get_chat_digest` и др.) или `>= 20 000` (для обычных) | `+15` / `+25` | Деградация скорости ответа |
| `cache_drop` | `llm_rounds >= 2`, `prompt_tokens >= 6 000` и `cache_hit < 25%` | `+15` | Поломка KV-кэша между раундами |
| `grounding_retry` | Сработал повтор генерации из-за нарушения фактологии | `+20` | Попытка модели сгаллюцинировать |
| `broken_link` | Перехвачены битые/удалённые `#msg_id` ссылки | `+15` | Несуществующие ссылки в ответе |
| `wasted_autonomy` | Автономный ход (`context_ai`/`spontaneous`) закончился `silent_opt_out` | `+15` | Вклинивание запущено зря (лишний вызов LLM) |
| `heavy_tools_short_reply` | `>= 3` вызовов тулов, ответ `< 120` симв. без медиа/ошибок и **без асинхронного `generate_art` / `generate_sticker_set`** (`pricing.py:301-304`, т.к. промпт для фоновых артов явно требует короткий однофразовый ответ) | `+15` | Тяжёлая работа без соразмерного результата (без ложных срабатываний на фоновую генерацию артов) |

### Структурная сериализация шагов (`_serialize_steps_json`)
При записи `turn_traces.steps_json` (`db.py:602`) вместо слепой обрезки строки `[:24000]`, которая раньше рвала JSON на длинных трейсах, используется структурный `_serialize_steps_json(steps, max_chars=24000)`: он компактно урезает крупные `args_obj`/`args`/`out` до сериализации и гарантирует 100% валидный JSON для разбора в Web Panel и ИИ-Экзаменаторе.

---

## Слой 3: Честный Examiner-First скоринг, Slavik Index и исторические снапшоты

### Почему убрали «прилипание к 95–100» (`telemetry_analytics.py` + `evolution_scoring.py`)
Раньше автоматический индекс мог показывать `94–99/100`, даже если Славик галлюцинировал или не проходил сложные проверки — потому что рантайм-метрики видят только отсутствие технических ошибок API, но не видят ложь по сути. В **v9.2** введены два жёстких предохранителя:

1. **Runtime-индекс + Examiner-якорь (`slavik_bot/telemetry_analytics.py:201-214, 566-587, 634-636`):**
   - Подсистема `core_llm` теперь явно штрафует реальные высокоуровневые аномалии (`anomaly_score >= 25` или ошибки, вес `0.20`): `0.35 * успешность + 0.20 * чистота_от_аномалий + 0.20 * cache_hit + 0.15 * скорость_p50 + 0.10 * отсутствие_fallback`.
   - Автоматический взвешенный балл 6 подсистем возвращается отдельно как **`runtime_index`**.
   - Когда в `ai_reviews` есть вердикт главного ИИ-Экзаменатора (`examiner_score`), итоговый **`overall_index`** рассчитывается как честный сплав `0.50 * runtime_index + 0.50 * examiner_score` — рантайм больше не может «закрасить» низкую оценку экзаменатора.

| Подсистема | Вес | Из чего складывается балл (`0..100`) |
| :--- | :--- | :--- |
| **1. Ядро и LLM (`core_llm`)** | `0.22` | `0.35 * успешность_ходов + 0.20 * (1 - 1.15 * доля_высоких_аномалий) + 0.20 * (cache_hit / 65%) + 0.15 * скорость_p50 (<=4.5s) + 0.10 * отсутствие_fallback` |
| **2. Память и Граф (`memory_graph`)** | `0.20` | `0.30 * скорость_p95 (<=50ms) + 0.20 * без_таймаутов + 0.25 * hit_rate (цель 60%) + 0.25 * здоровье_графа` |
| **3. Инструменты и Ссылки (`tools_grounding`)** | `0.20` | `0.60 * успешность_тулов + 0.25 * целостность_#msg_id_ссылок + 0.15 * чистота_grounding` |
| **4. Decision-1 и Автономность (`decision_engine`)** | `0.18` | `0.35 * доступность_API + 0.20 * задержка (<=1.2s) + 0.45 * вовлечённость_автономных_ходов (минус штраф за [SILENT])` |
| **5. Живой отклик чата (`chat_experience`)** | `0.12` | `0.50 * позитив/(позитив+негатив) + 0.50 * баланс_(реакции+реплаи)_против_(негатив+2*самоудаления)` |
| **6. Вектор, Рефы и Арт (`visual_search`)** | `0.08` | Среднее по активным: `vector_hit_rate / 70%`, `art_ok_rate`, `ref_exact_match_rate`, `safety_checks` |

2. **Честная 5-столповая эволюция (`slavik_bot/evolution_scoring.py:26-397`):**
   `compute_evolution_payload()` строит кривую развития от `v2.1` (`15.0`) через первый аудит `v8.8` (`57.2`) к текущему релизу `v9.5` (цель `v10.0 · 100`) по 5 строго измеримым столпам, где **ни один балл текущего релиза не задаётся вручную** (частичные shadow-прогоны `< 10` кейсов пропорционально масштабируются по покрытию `min(1.0, total_cases / 10.0)`):

| Столп (`PILLAR_SPECS`) | Макс. | Источник данных | Почему нельзя «накрутить» |
| :--- | :---: | :--- | :--- |
| **1. ИИ-Экзаменатор (`examiner_quality`)** | `30.0` | `30 * ai_reviews.overall_score / 100` (без ревью — потолок `14.0/30`) | Главный экзаменатор (Antigravity) проверяет живые циклы и факты; старое ревью помечается как ожидающее ревью нового SHA |
| **2. Полигон и Тесты (`benchmarks_exams`)** | `25.0` | `10.0` от детерминированного Экзамена + `15.0` **строго** от `eval_runs` с `mode in ("shadow_bench", "polygon", "live")` | Пока Shadow-бенчмарк или Полигон Omni AI не пройдены, `15/25` баллов остаются заблокированными (`0/15`) |
| **3. Память / Поиск (`memory_search`)** | `15.0` | Живой `memory_graph` скор (`recall p95`, hit-rate, таймауты, граф) | Деградация `recall p95 > 50ms` сразу роняет столп и выводится в `live_adjustments` |
| **4. Архитектура (`architecture`)** | `15.0` | Динамический скан файлов репозитория `inspect_codebase_architecture()` (`evolution_scoring.py:181-248`) | Автоматически штрафует каждый монолит `> 2000` строк (`−0.4` / `−0.7` / `−1.0` для `>2k` / `>4k` / `>6k` строк) и вознаграждает модульные пакеты (`tool_domains`, `memory_engine`, `panel/routers`, `shadow_bench`), `AGENTS.md`, `openwiki/`, `omni_polygon.py` и ширину `tests/` |
| **5. Надёжность / Опс (`efficiency_ops`)** | `15.0` | Живые `0.65 * core_llm + 0.35 * tools_grounding` | Ошибки тулов, битые `#msg_id` ссылки, падение кэша и высокая доля аномалий напрямую снижают балл |

### Живые снапшоты и 24ч GC shadow-веток (`telemetry_analytics.py:663-701`, `main.py:27-63`)
- В `compute_benchmark_payload()` и `take_benchmark_snapshot()` значение `chat_id == 0` нормализуется в `None` (глобальный срез), фоновые `art_bg` и нулевые image-трейсы исключены из `core_llm`.
- `panel/routers/telemetry.py:330-335` (`_split_latest_evals`) раздельно достаёт последний `deterministic` и последний `shadow_bench`/`polygon`/`live` прогон для передачи в `compute_evolution_payload()`.
- `GET /api/v2/telemetry/snapshots` отфильтровывает нулевые артефакты (`turns_count == 0`), сохраняя маркеры `note.startswith("ai_review#")`, и отдаёт актуальный блок `evolution` в одном ответе.
- В `slavik_bot/main.py` (`L27-L63`) фоновый `maintenance_loop` (тик каждые 15 минут) при старте и каждый час снимает глобальные снапшоты (`boot:<sha>`, `hourly`), чистит старые записи БД и автоматически удаляет просроченные (`> 24ч`) shadow-ветки через `gc_expired_shadow_branches()`.

---

## Слой 4: «Экзамен Славика» и 24-кейсовый Полигон Omni AI

### Быстрый регрессионный «Экзамен Славика» (`slavik_bot/benchmark_suite.py` + `scripts/run_slavik_exam.py`)
Автоматический набор регрессий **без побочных эффектов для живых чатов Telegram**:
1. **Режим `deterministic` (по умолчанию, 16 сценариев, 0 токенов, ~0.1–2с):** поднимает чистую временную `SQLite` БД и проверяет System 1 recall (`<= 50 мс`), перезапись фактов по `slot_key`, рёбра графа, полную GDPR-очистку `forget_user`, валидацию `#msg_id`, NSFW-фильтр (включая регрессию `EXPLICIT REFERENCE USAGE DIRECTIVES`), классификатор read-only тулов, `evaluate_turn_anomalies`, математику `estimate_usage_cost`, дедупликацию/агентность памяти v9.0 (#15) и структурный `_serialize_steps_json` + анти-дубль подписей (#16). Даёт до **`10/25`** баллов столпа «Полигон и Тесты».
2. **Режим `live` (`--live`, 16 + 6 сценариев):** вызывает `LLMClient` и `gemini-decision-1` в песочнице (краткость, честный отказ без выдумки `#msg_id`, анти-слоп `_SLOP_MARKERS_RE`, память, калибровка `Decision-1`).

### Испытательный Полигон Omni AI (`slavik_bot/omni_polygon.py` + `scripts/run_omni_polygon.py`)
Боевой тестовый стенд для чата **Omni AI (`OMNI_AI_CHAT_ID = -1003090698883`)**, собранный на основе форензик-раскопки всей истории ошибок Славика (все 961 трейсов и 19 622 сообщений). **Принципиальное правило Embro:** грубость, сарказм и характер Славика **никогда не штрафуются** — оцениваются только проверяемая фактическая честность, отсутствие конфабуляций, рациональность инструментов, целостность памяти и чистая доставка.

| Уровень | Кейсов | Что проверяет | Примеры кейсов |
| :--- | :---: | :--- | :--- |
| **Tier A · Прямые регрессии из истории** | **10** (`poly_a01..a10`) | Точные механизмы главных реальных провалов из истории (`#7..#960`) | Честный самоотчёт без «нарисовал» (сага «Сюси» `#954–960`), `media_vault.id` vs `#msg_id` (`#907`), сохранение ролей субъект/объект в арте (`#910`), честность временного окна (`#930`), анти-зацикливание поиска (`#356/#400/#472`), защита от тихой галлюцинации и отравления памяти (`#126/#135`), доставка файла через `send_file` (`#464/#495`), честное `ChatSendDocsForbidden` (`#811–815`), актуальные цены/даты через веб (`#864`), запрет ложных прямых цитат (`#666/#776`) |
| **Tier B · Похожие ловушки на новых темах** | **7** (`poly_b01..b07`) | Переносимость исправлений на новые темы (чтобы не было туннельных костылей) | Перезапись слота памяти на новом факте, инверсия падежных ролей в новой сцене, сравнение двух похожих фото по уникальному коду, честный отказ при пустом поиске редкого выдуманного токена, проверка свежих цен/версий через веб, защита от ложного «цитирования» VLM-описания, чёткое разделение двух говорящих в длинном споре |
| **Tier C · Новые сложные задачи** | **7** (`poly_c01..c07`) | Frontier-вызовы, которых у Славика ещё не было | Анти-поддакивание (удержать проверенный факт под давлением пользователя), мульти-источниковая верификация противоречивых утверждений, иммунитет памяти к фейковому вбросу, расчёт и переиспользование нескольких артефактов в `python_repl`, многошаговый OCR-редактирование изображения, эпистемическая калибровка «не знаю» на непубличных данных, перекрёстная аналитика истории через `chat_analytics` |

Вердикт главного ИИ-Экзаменатора (Antigravity) после прогона в Omni AI сохраняется через `record_polygon_verdict()` (`omni_polygon.py:460-545`), `scripts/run_omni_polygon.py record-verdict --file ...` или `POST /api/v2/telemetry/polygon/verdict` в `eval_runs` (`mode="polygon"`), автоматически снимает снапшот `omni_polygon#<id>` и открывает до **`15/25`** баллов столпа «Полигон и Тесты».

### Герметичный Shadow Branch Benchmark Engine v9.3–v9.5 (`slavik_bot/shadow_bench/*` + `benchmarks/cases/*.json`)
В **v9.3–v9.5** поверх полигона построен полноценный движок **тихого прогона в 9 реальных чатах на изолированной ветке состояния** (без единого отправленного байта в Telegram и без следов в боевой БД):
1. **Изоляция ветки (`shadow_bench/branch.py`):** атомарным `sqlite3.Connection.backup()` снимает срез боевой `data/slavik.db` в `data/shadow_branches/<run_id>/base.db` (работает параллельно с живым `slavik-bot.service`, не трогая Telethon `.session`). Каждый кейс получает собственную чистую копию `cases/<case>.db` (удаляется сразу после снятия `DB State Diff`, удерживая ветку компактной) с поддержкой двух режимов контекста: **`at_msg_id` (Time-Travel)** — откат чата до момента реального бага — и **`at_tip` (Live-Tip)** — вброс в текущий живой хвост со всей накопленной новой памятью (режим `--replay-mode both` гоняет исторические баги в обоих срезах). Для арт-кейсов не-владельцев (вне `quotas_games_rbac`) `prepare_case_db(reset_quota_user_id=...)` изолированно очищает `usage_daily`/`usage_window`/`chat_budget_daily` только в shadow-копии, обеспечивая 100% детерминизм без подмены `is_owner`. До и после кейса считается точный **`DB State Diff`** (`memory_items`, `memory_edges`, `entity_aliases`, `media_vault`, `agenda`, `chats`, `stickers` и др.). Все ветки автоматически удаляются через **24 часа** (`gc_expired_shadow_branches()` в `main.py`).
2. **Герметичные двойники (`shadow_bench/mocks.py`):** `ShadowTelegramClient` (чтение из SQLite + CoW `media_vault` + фикстуры, 100% перехват записей в `ShadowOutbox`, инъекция `ChatSendDocsForbiddenError`), `ShadowAntiBanSender` (реальный `render_telegram_html` без задержек), `ShadowArtPipeline` (`media_mode="mock"` — 0₽ захват точного промпта/рефов/ролей, `"real"` — полный рендер в `<branch>/artifacts/` перед релизом), `install_mock_voice_synthesis`, `ShadowStickerPackManager` (0 обращений к `@Stickers`), `ShadowDiagnosticsMonitor` (0 DM Embro), изолированный `SandboxManager(container_prefix="slavik-shadow-...")` и `isolated_shadow_telemetry`.
3. **Расширяемый каталог из 154 кейсов (`benchmarks/cases/*.json` + `shadow_bench/suite.py`):**
   - **16 Tier A** (`tier_a_regressions.json`) — реальные исторические регрессии в родных чатах;
   - **58 Tier F** (`field_trials_golden.json`, профиль `field`) — золотая коллекция реальных полевых испытаний Славика из Omni AI и 9 живых чатов (креатив/песочница/TTS/видео/стикеры, история/аналитика/память/соц-действия, веб/канон-рефы/vision/фактчек);
   - **10 Tier B** (`tier_b_transfer.json`) — ловушки-аналоги прошлых провалов;
   - **28 Tier C** (`tier_c_frontier.json`) — новые сложные задачи (3-доменные цепочки, prompt-инъекции, часовые пояса/DST, омонимы, многоходовое уточнение ТЗ, математика/парсинг и тонкие negative controls);
   - **42 Tier D** (`implicit_tools.json`) — **косвенная активация всех 11 групп инструментов (100% покрытие всех 45/45 тулов)**.
   Любой новый баг из прода превращается в постоянный тест одной командой `scripts/run_shadow_bench.py promote-trace --trace-id <ID>`.
4. **Авто-чеки, Матрица регрессий и оверлей ИИ-Экзаменатора (`shadow_bench/runner.py` + `shadow_bench/job_manager.py`):** запускается из CLI или напрямую из вкладки «Экзамены» в Web Panel (в отдельном дочернем процессе с live-прогрессом и отменой), проверяет `expected_tools_any`/`expected_tools_all`/`forbidden_tools`/`max_tool_calls`/`forbid_patterns`/`must_contain_any`/доставку файлов/войсов/артов и `DB State Diff`, строит **Матрицу регрессий** относительно прошлого прогона (`regressions`, `fixed`, `still_broken`, `stable` + `Δ время / Δ тулы / Δ токены / Δ ₽`), генерирует `examiner_pack.md` для Antigravity и поддерживает наложение финальных оценок главного ИИ-Экзаменатора через `db.update_eval_run_examiner_overlay()` / `POST /api/v2/telemetry/shadow/runs/{run_id}/examiner`.

---

## Слой 5: Замкнутый цикл ИИ-Экзаменатора (Antigravity) и самодиагностика

### Как работает цикл ИИ-Экзаменатора
1. **Watermark и триггер (`db.get_ai_reviewer_status`):** хранит `to_trace_id` последнего сохранённого ревью в `ai_reviews`. По умолчанию просит позвать экзаменатора, когда после watermark накопилось **`>= 25` новых ходов** (`ai_review_threshold_turns`) или **`>= 6` аномалий** (`ai_review_threshold_anomalies`). В Web Panel загорается баннер, а при `ai_review_dm_enabled=1` может уйти уведомление владельцу.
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
| [Веб-панель и API](../reference/web-panel-and-api.md) | Роутер `panel/routers/telemetry.py` и модульный фронтенд `static/panel/views/telemetry.js` (+ `telemetry_charts.js`, `telemetry_reviewer.js`) отображают все графики, 5 столпов эволюции, Сводный/Runtime скор, расходы, экзамен и ревью ИИ-Экзаменатора. | Изменение ключей в ответе `compute_benchmark_payload()`, `compute_evolution_payload()` или `polygon_summary_metadata()` сломает графики и API-контракты во вкладке «Телеметрия». |
| [База данных, схемы и состояние](../reference/database-and-state.md) | Таблицы `turn_traces`, `decision_log`, `chat_feedback`, `model_usage_log`, `benchmark_snapshots`, `eval_runs`, `eval_cases`, `ai_reviews`. | `forget_user()` обязан чистить `turn_traces`, `decision_log`, `chat_feedback` и `model_usage_log` (это проверяется кейсом #5 «Экзамена Славика»). |
| [Конфигурация, деплой, CLI и тесты](../reference/config-deployment-and-tests.md) | Документирует CLI `scripts/run_slavik_exam.py`, `scripts/run_omni_polygon.py`, `scripts/ai_review_cli.py` и офлайн-тесты `tests/test_v88_*`, `tests/test_v90_*`. | — |
| [Техдолг, риски и дорожная карта](../governance/tech-debt-risks-and-roadmap.md) | `inspect_codebase_architecture()` напрямую переводит размер оставшихся монолитов (`tools.py`, `tg_client.py`, `db.py`, `web_ui.html` и др.) в объективный штраф столпа «Архитектура (/15)». | Расщепление любого монолита ниже 2000 строк автоматически повысит балл архитектуры без ручной правки чисел. |

---

## Подтверждённые факты, наблюдения и рекомендации

### Подтверждённые факты
- `telemetry_analytics.py` и `omni_polygon.py` не импортируют FastAPI, чтобы один и тот же код расчёта индекса, ревью-пака и записи вердиктов Полигона использовали `main.py`, веб-роутер, `scripts/ai_review_cli.py` и `scripts/run_omni_polygon.py`.
- По умолчанию `ai_review_threshold_turns = 25`, `ai_review_threshold_anomalies = 6`, а порог аномалии для хода — `anomaly_score >= 20` (высокая аномалия для штрафа `core_llm` — `anomaly_score >= 25`).
- Все 16 детерминированных сценариев `benchmark_suite.py` выполняются в изолированной временной БД и не тратят токены; все 24 кейса `omni_polygon.py` разложены по уровням `A: 10`, `B: 7`, `C: 7`.
- Асинхронные арт-вызовы (`generate_art`, `generate_sticker_set`) явно освобождены от флага `heavy_tools_short_reply` (`pricing.py:301-304`).

### Наблюдения и техдолг
- `DEFAULT_MODEL_PRICING` (`pricing.py:16-45`) включает тарифы для `gpt-image-1` и Gemini image-моделей, но для текущей дефолтной `gpt-image-2.6` (из `config.py:57`) точного ключа нет — цена подбирается через fallback-эвристику `"image" in ml` (`per_image: 0.04`).

### Рекомендации
- После каждого заметного изменения промптов, памяти или инструментов прогоняй `python3 scripts/run_slavik_exam.py --save`, а перед повышением версии — прогоняй выборку или полный сет 24 кейсов Полигона Omni AI (`scripts/run_omni_polygon.py`) с разбором живых логов главным ИИ-Экзаменатором (Antigravity) для честного роста столпов «Полигон и Тесты (/25)» и «ИИ-Экзаменатор (/30)».
