---
type: "Механизм"
title: "Наблюдаемость, 6-фазный Waterfall, Экзамен 20/20, Shadow Bench (170) и ИИ-Оценщик"
description: "Система наблюдаемости и бенчмарков Slavik Bot v9.6: 6-фазный Waterfall хода, SLA-тиры p50/p90/p95, KV-кэш по моделям, детектор unbatched_serial_calls, runtime-health, 20/20 детерминированный Экзамен, 170-кейсовый Shadow Bench с Omni-Gauntlet v2 и Artifact QA, 5-столповая эволюция v9.6 и ИИ-Экзаменатор."
tags: [telemetry, observability, waterfall, billing, benchmark, shadow-bench, omni-gauntlet, artifact-qa, ai-reviewer, v9-6]
verified:
  - by: openwiki/0.9.0
    at: 2026-12-03T18:57:47.960Z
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
  - id: openwiki-source-bed99598145e0a378b9fdab2
    resource: repo://slavik_bot/shadow_bench/artifact_qa.py
  - id: openwiki-source-c67887ae62397db95336ddd0
    resource: repo://slavik_bot/shadow_bench/branch.py
  - id: openwiki-source-07c6dfd4e03298974c8eed0d
    resource: repo://slavik_bot/shadow_bench/mocks.py
  - id: openwiki-source-8f458e211b92e3071a158fbc
    resource: repo://slavik_bot/shadow_bench/runner.py
  - id: openwiki-source-9e76a01d47630142af327136
    resource: repo://slavik_bot/shadow_bench/suite.py
  - id: openwiki-source-c931d4e63a59c66a03d40b2a
    resource: repo://slavik_bot/telemetry_analytics.py
  - id: openwiki-source-19974d201beaa2d963c6e1d7
    resource: repo://slavik_bot/telemetry.py
  - id: openwiki-source-59dba44789b6244b32f4392a
    resource: repo://slavik_bot/time_parser.py
generated: { by: "antigravity", at: "2026-12-03T18:57:47.960Z" }
---

# Наблюдаемость, 6-фазный Waterfall, Экзамен 20/20, Shadow Bench (170) и ИИ-Оценщик

> **Аналогия:** бортовой самописец с разложением каждого полёта по 6 фазам времени, счётчиком топлива (₽/$), детектором «холостых кругов» (лишних небатченных вызовов), испытательным полигоном на 170 реальных и стрессовых сценариев (с автоматической инспекцией сгенерированных картинок/документов/войсов) и главным ИИ-Экзаменатором (Antigravity), задающим честный потолок оценки.

---

## Замкнутый цикл наблюдаемости, Omni-Gauntlet v2 и ИИ-Экзаменатора

```mermaid
flowchart TB
    TURN["Живой ход Славика (telemetry_scope + 6-фазный тайминг)"] --> TEL["SlavikTelemetry (gzip JSONL + ring 1500 + journald)"]
    TURN --> DIAG["DiagnosticsMonitor (turn_traces + phases_json + DM алерты)"]
    LLM["LLMClient._dispatch_usage()"] --> USAGE[("model_usage_log (токены, кэш, ₽/$)")]
    TURN --> ANOM["evaluate_turn_anomalies() (+ unbatched_serial_calls + batching_efficiency_pct)"]
    ANOM --> TRACES[("turn_traces + decision_log + chat_feedback")]

    TEL --> BENCH["compute_benchmark_payload() (Waterfall, SLA-тиры, KV-кэш, Chat Vibe, overall_index)"]
    TRACES --> BENCH
    USAGE --> BENCH

    MAIN["main.py maintenance_loop (старт + каждый час)"] --> SNAP["take_benchmark_snapshot() → benchmark_snapshots"]
    BENCH --> SNAP
    EXAM["«Экзамен Славика» (benchmark_suite.py: 20 det + 6 live)"] --> EVALDB[("eval_runs + eval_cases")]
    SB["Shadow Bench v9.6 (170 кейсов: A/B/C/D/F + 16 Tier G Gauntlet + artifact_qa)"] --> EVALDB

    TRACES --> WM{"Watermark: ≥25 ходов или ≥6 аномалий?"}
    WM -->|"да"| PACK["build_review_pack()"]
    PACK --> AG["ИИ-Экзаменатор (Antigravity: ai_review_cli.py + overlay-examiner)"]
    AG --> REVDB[("ai_reviews + eval_runs")]
    REVDB --> EVO["evolution_scoring.py (v9.6: 5 честных столпов 0..100 + скан монолитов)"]
    BENCH --> EVO
    EVALDB --> EVO
```

---

## Слой 1: Сквозная телеметрия и 6-фазный Waterfall (`telemetry.py`, `db.py`, `diagnostics.py`)

1. **`telemetry_scope` (`telemetry.py`):** использует `contextvars` (`_CV_TURN_ID`, `_CV_CHAT_ID`, `_CV_USER_ID`, `_CV_MSG_ID`), чтобы сквозным образом склеивать события и биллинг всех подсистем с активным ходом. События пишутся в gzip-ротируемый JSONL (`25 МБ × 10`), кольцевой буфер `deque(maxlen=1500)` и `journald` с автоматическим редактированием секретов (`_REDACT_PATTERNS`).
2. **6-фазный Waterfall (`turn_traces.phases_json`):** в **v9.6** каждый завершённый ход сохраняет точный профиль времени в колонке `phases_json` (`db.py`): `pre_turn_db_ms`, `recall_ms`, `llm_ms`, `tools_ms`, `sandbox_boot_ms`, `sender_pacing_ms` и выбранный адаптивный `effort` (`none`/`low`/`medium`).
3. **Структурная сериализация шагов (`_serialize_steps_json`, `db.py:603-645`):** безопасно сжимает `steps_json` в пределах 24 КБ без обрыва JSON.
4. **Самодиагностика (`diagnostics.py:20-151`) и парсер расписаний (`time_parser.py:25-161`):** `DiagnosticsMonitor` пишет `turn_traces` (включая `phases_json`) и шлёт Owner DM-алерты (кулдаун 30 мин) при 3 подряд сбоях LLM или 3 ошибках Docker за 15 мин; русский парсер `UTC+5` вынесен в `time_parser.py` с реэкспортом.

---

## Слой 2: Биллинг и детектор «нерациональности без ошибок» (`slavik_bot/pricing.py`)

- **`estimate_usage_cost` (`pricing.py:12-210`):** считает USD/RUB по `DEFAULT_MODEL_PRICING` (включая `gpt-6.1-terra`, курс по умолчанию `95 ₽/$`, настраивается через `pricing_config_json`).
- **`evaluate_turn_anomalies()` (`pricing.py:213-334`):** помимо `error`, `tool_error`, `duplicate_tool_call`, `high_steps`, кэш-калиброванного `token_burn`, `slow_turn`, `cache_drop`, `grounding_retry`, `broken_link`, `wasted_autonomy` и `heavy_tools_short_reply` (с исключением для асинхронных `generate_art`/`generate_sticker_set`), в **v9.6** добавлены:
  - **`unbatched_serial_calls`** (`+12` к `anomaly_score`): ловит случаи, когда агент вызвал один и тот же батч-совместимый инструмент (`chat_inspect_image`, `web_inspect_image`, `web_search`, `web_image_search`, `chat_read_context`, `fetch_url`, `send_web_image`, `memory_open`) ≥2 раз подряд вместо одного батч-вызова;
  - **`batching_efficiency_pct` (`0..100%`)**: процент эффективности батчинга за окно.

---

## Слой 3: Аналитика дашборда v9.6 и 5-столповая эволюция (`telemetry_analytics.py`, `evolution_scoring.py`)

### Новые метрики `compute_benchmark_payload()` (`telemetry_analytics.py:570-780`)
- **`waterfall_avg_ms`:** среднее время по 6 фазам хода для стекового графика на дашборде `telemetry.js`.
- **`sla_tiers`:** раздельные `p50 / p90 / p95` (с масштабом `0.50 / 0.90 / 0.95`) и средняя стоимость `₽` по трём классам сложности: `banter_0tool` (цель ≤3.5с), `lookup_light` (цель ≤9с), `heavy_sandbox` (цель ≤28с).
- **`cache_by_model`:** реальный `cache_hit_pct`, `avg_llm_ms` и расходы `₽` в разрезе каждой модели (`gpt-6.1-terra`, `deepseek-v4.1-flash` и др.).
- **`memory_precision` и `chat_vibe`:** среднее число принятых фактов System 1 и пульс живого отклика (реакции/реплаи/удаления) по каждому чату.
- **Runtime Health и 1-клик промоушен (`panel/routers/telemetry.py:667-745`):** `GET /api/v2/telemetry/runtime-health` отдаёт состояние `SandboxWarmPool` (`warm_ready`, `warm_hits`, `avg_boot_ms`), свободное место на eMMC и объём `shadow_branches`; `POST /api/v2/telemetry/traces/{turn_id}/promote-case` в 1 клик превращает проблемный трейс из UI в постоянный кейс Shadow Bench.
- **Examiner-якорь:** при наличии вердикта в `ai_reviews` итоговый `overall_index = 0.50 * runtime_index + 0.50 * examiner_score`; глобальные снапшоты (`chat_id=None`) пишутся при старте и каждый час в `main.py` с авто-GC просроченных >24ч shadow-веток.

### 5-столповая эволюция (`slavik_bot/evolution_scoring.py:1-406`)
Архивирован этап **`v9.5 (85.8)`**, текущий релиз — **`v9.6`** (цель `v10.0 · 100`) по пяти честным столпам:
1. **ИИ-Экзаменатор (`/30`)** — из `ai_reviews.overall_score`;
2. **Полигон и Тесты (`/25`)** — `10` от детерминированного Экзамена 20/20 + `15` от `shadow_bench`/`polygon`/`live` (с пропорциональным масштабированием покрытия для прогонов <10 кейсов);
3. **Память / Поиск (`/15`)** — живой `memory_graph`;
4. **Архитектура (`/15`)** — динамический скан `inspect_codebase_architecture()` (в `v9.6` поднялся до **`11.3/15`** после выведения `tools.py` из монолитов);
5. **Надёжность / Опс (`/15`)** — живые `0.65 * core_llm + 0.35 * tools_grounding`.

---

## Слой 4: «Экзамен Славика» (20/20) и Shadow Bench Omni-Gauntlet v2 (170 кейсов)

### Детерминированный Экзамен (`benchmark_suite.py:76-680` + `scripts/run_slavik_exam.py`)
Расширен с **16 до 20** нуль-токеновых проверок (плюс 6 опциональных `--live`): к базовым 16 инвариантам памяти/GDPR/`#msg_id`/NSFW/биллинга в **v9.6** добавлены 4 новые проверки:
1. `v96_50_tools_and_host_read_skill` — ровно 50 тулов и хостовый `read_skill` `<250мс` без Docker;
2. `v96_chat_sql_redteam_isolation` — строгий read-only `SELECT` по текущему чату и блокировка 4/4 атак (`settings`, `ATTACH`, `PRAGMA`, `WITH RECURSIVE`);
3. `v96_concurrent_wal_ro_recall_sla` — lock-free `recall_system1` через RO WAL-пул под конкурентной записью (`<80мс`);
4. `v96_batch_sheet_adaptive_effort_and_artifact_qa` — сборка контакт-листа Vision, `choose_adaptive_reasoning_effort` и детекция пустых/битых артефактов в `artifact_qa.py`.

### Shadow Branch Benchmark Engine v9.6 (`slavik_bot/shadow_bench/*`, **170 кейсов**, 50/50 тулов)
1. **Каталог из 170 кейсов (`shadow_bench/suite.py`, `benchmarks/cases/*.json`):**
   - `16` Tier A (`tier_a_regressions.json`), `58` Tier F (`field_trials_golden.json`), `10` Tier B (`tier_b_transfer.json`), `28` Tier C (`tier_c_frontier.json`), `42` Tier D (`implicit_tools.json`),
   - **+`16` Tier G (`omni_gauntlet_v2.json`, профиль `--suite gauntlet`)**: проверка всех 5 новых примитивов (`read_skill`, `inspect_attachment` cp1251 CSV и prompt-injection в файле, `chat_sql`, `live_quote` UTC + спарклайн, `telegram_poll` quiz), батч-Vision, 4-ходовый stateful марафон, динамически параметризованный `dynamic_seed` расчёт Excel-сметы, пение через `send_voice(lyrics_query=...)`, `custom_show + poll` и чистый negative control (0 тулов на вечной CS-теории).
2. **Ускорение ветвления и QA артефактов:**
   - `shadow_bench/branch.py` использует CoW-клонирование `cp --reflink=auto` (с fallback на `shutil.copy2`) и schema-safe автосоздание чата;
   - `shadow_bench/mocks.py` перехватывает нативные Telegram-опросы `InputMediaPoll` как структурированные события `kind="poll"` (без создания пустых `.bin`);
   - `shadow_bench/artifact_qa.py` автоматически проверяет каждый доставленный файл на целостность (PNG/JPG: разрешение + `max_channel_stddev` против пустых/чёрных картинок; GIF/MP4: кадры/размер; OGG/WAV: аудио-заголовки; PDF/DOCX/XLSX: структура и непустота);
   - `shadow_bench/runner.py` поддерживает `dynamic_seed`, `target_par` оценку эффективности, пробел-толерантное совпадение чисел в `must_contain_any` (`3 360` == `3360`) и форвардинг `reply_to_id`, а `telemetry_exams.js` показывает inline-превью артефактов (PNG/OGG) и селектор сравнения `Run A vs Run B`.

---

## Связанные страницы
- [Агентные инструменты (50), батчинг, SandboxWarmPool и навыки](./tools-sandbox-and-skills.md)
- [Жизненный цикл хода Telegram и Speed Engine v9.6](./telegram-turn-lifecycle.md)
- [Веб-панель и REST API](../reference/web-panel-and-api.md)
- [Технический долг, архитектурные риски и дорожная карта](../governance/tech-debt-risks-and-roadmap.md)
