---
type: "Механизм"
title: "Наблюдаемость, 6-фазный Waterfall, Экзамен (21 проверка), Shadow Bench и ИИ-Оценщик"
description: "Уровень 3: система наблюдаемости и бенчмарков Slavik Bot v12.0 — 6-фазный Waterfall хода, SLA-тиры p50/p90/p95, биллинг pricing.py (вкл. gpt-6.2-sol и stealth/tinsel-alpha), KV-кэш по моделям, (21 проверка) детерминированный Экзамен, 252-кейсовый каталог Shadow Bench (вкл. toster_archive_exam и mashup_exam), scripts/mashup_bench.py и ИИ-Экзаменатор."
tags:
  - telemetry
  - observability
  - waterfall
  - billing
  - benchmark
  - shadow-bench
  - omni-gauntlet
  - artifact-qa
  - ai-reviewer
verified:
  - by: openwiki/0.9.0
    at: 2026-12-31T13:16:51.983Z
sources:
  - id: openwiki-source-927eaccff3bc027aa54a7618
    resource: repo://scripts/replay_history.py
  - id: openwiki-source-cc7d591773d1b2af9ca25944
    resource: repo://scripts/run_ablation_exam.py
  - id: openwiki-source-d0259806d7934bf10ae6ea3e
    resource: repo://scripts/run_omni_polygon.py
  - id: openwiki-source-29f926cdff542b89004d8a23
    resource: repo://scripts/voice_exam.py
  - id: openwiki-source-483f588e5f424fc9865733e2
    resource: repo://slavik_bot/benchmark_suite.py
  - id: openwiki-source-98471008d4625dac7af1950f
    resource: repo://slavik_bot/db_usage.py
  - id: openwiki-source-10618a45252c66df7d6f04e2
    resource: repo://slavik_bot/diagnostics.py
  - id: openwiki-source-2eb541d46bb544ba6f513638
    resource: repo://slavik_bot/evolution_scoring.py
  - id: openwiki-source-83494e55345253327c7f048d
    resource: repo://slavik_bot/flight.py
  - id: openwiki-source-1e363b4b117e01c310d34333
    resource: repo://slavik_bot/harness.py
  - id: openwiki-source-e1ea0690d48544640a1c53a8
    resource: repo://slavik_bot/llm_chat.py
  - id: openwiki-source-9ca2e5239d29a1df97a4f3bc
    resource: repo://slavik_bot/main.py
  - id: openwiki-source-d7f4de37015be62d8e76a0fe
    resource: repo://slavik_bot/memory_engine/afterthought.py
  - id: openwiki-source-14dd0837986d7a4e59cd6960
    resource: repo://slavik_bot/omni_polygon.py
  - id: openwiki-source-86ded913ea398d770e1ad6b0
    resource: repo://slavik_bot/panel/routers/telemetry.py
  - id: openwiki-source-bce097d3435748dcfa62518b
    resource: repo://slavik_bot/pricing.py
  - id: openwiki-source-330d820bd083c517b1d00e1c
    resource: repo://slavik_bot/scenes.py
  - id: openwiki-source-c67887ae62397db95336ddd0
    resource: repo://slavik_bot/shadow_bench/branch.py
  - id: openwiki-source-bd25647f2375598e5337e0a6
    resource: repo://slavik_bot/shadow_bench/history.py
  - id: openwiki-source-6254541335def5bd58c6051b
    resource: repo://slavik_bot/shadow_bench/perception.py
  - id: openwiki-source-aeb163aedc3d672259fcb117
    resource: repo://slavik_bot/shadow_bench/v35.py
  - id: openwiki-source-c931d4e63a59c66a03d40b2a
    resource: repo://slavik_bot/telemetry_analytics.py
  - id: openwiki-source-19974d201beaa2d963c6e1d7
    resource: repo://slavik_bot/telemetry.py
  - id: openwiki-source-36a5b2ad03575cedd8ee0f08
    resource: repo://slavik_bot/turn_loop.py
  - id: openwiki-source-cc4ae8193e58df62410ff28a
    resource: repo://tests/test_v410_w0_w11_batch_and_ledger.py
generated: { by: "codex", at: "2026-12-31T13:16:51.983Z" }
---

# Наблюдаемость, 6-фазный Waterfall, Экзамен (21 проверка), Shadow Bench и ИИ-Оценщик

В пресете v35_24 восемь постановочных диалогов по три входа проходят через три ветки. Слепое сравнение открывается в voice.html. Для разбора маршрутов и доставки служит отдельный audit.json. Режим --dry-run подменяет ответы моделей и проверяет механизм прогона. Зачёт качества голоса остаётся за Embro.

На v34.4 `golden15` задаёт выборку. У исторических сцен проверяйте наличие условия задачи, у медиа — доступность файла. Для паузы проверяйте намерение автора и реакцию отдельно от длины текста. Смена SHA, модели или пресета требует отдельного каталога результатов, поскольку возобновление сопоставляет ключ сцены и режим. Для оценки семантического поиска отдельно проверьте реально показанные ссылки в ветке `with_vec_semantic`.


> **Аналогия:** бортовой самописец с разложением каждого полёта по 6 фазам времени, счётчиком топлива (₽/$), детектором «холостых кругов» (лишних небатченных вызовов), испытательным полигоном на **252** кейса (включая архив Тостера и мешапы `mashup_exam` / `scripts/mashup_bench.py`, с автоматической инспекцией сгенерированных картинок/документов/войсов) и главным ИИ-Экзаменатором (Antigravity), задающим честный потолок оценки.

---


## Теневой экзамен восприятия v34.3

`scripts/run_ablation_exam.py` воспроизводит одну сцену на одинаковом срезе базы в десяти режимах. Программа открывает исходную БД только для чтения. В частной копии она убирает будущие сообщения, отменяет поздние правки и срезает память по времени. Клиент Telegram и отправки медиа заменены имитацией. Внешние запросы ограничены разрешёнными маршрутами моделей. Проверка расходует их квоту.

```mermaid
flowchart LR
  Backup["SQLite backup"] --> Cut["Срез до реплики"]
  Cut --> Copy["Копия на режим"]
  Copy --> Chain["Ходы и уточнения"]
  Chain --> Review["JSON и слепое сравнение HTML"]
```

В каталоге 120 сцен. Сравнивайте `full` с одним изменением за раз. Метка `probe (history unavailable)` означает замену отсутствующего эпизода контрольной задачей. При отсутствии векторов или архива вариант помечается `unavailable`. Успешная техническая проверка не оценивает остроумие, правильность ответа или фактическую отправку. Эталонные реплики и названия вариантов скрыты под раскрывающейся секцией отчёта. Команды приведены в [руководстве по проверке](../reference/config-deployment-and-tests.md).

В обычном ходе `shown_refs` учитывает попавшие в контекст визуальные и графовые ссылки. Фоновое послевкусие проверяет связь с доставленным текстом и дословную выдержку перед учётом `used_in_reply`. Охват ограничен эпизодами с обратной связью. Пропуск графа по дедлайну выделен в `graph_skipped_deadline`.

## Слепой экзамен и проверка последовательных диалогов

В изолированной копии с отдельным снимком базы `scripts/replay_history.py` готовит набор через `--init`. Аргументы `--chain --ids` позволяют проиграть несколько выбранных ходов одной темы. Модель продолжает собственные ответы. Промежуточная переписка может отличаться от оригинала. Перед началом восстанавливаются только известные на тот момент реакции.

Поля `peak8_persona`, `peak8_core` и `peak8_coach` помогают проверить тексты запросов. Решение пропустить сообщение учитывается отдельно от качества ответа.

Для локального сравнения служит `scripts/voice_exam.py --results scenes.json --out private.html`. Передай массив сцен с уникальным `id`, текстом `trigger` и двумя или тремя ответами из `A`, `B`, `C`. Страница перемешивает варианты. Выбор хранится в браузере до выгрузки пользователем, настройки рабочего сервера остаются прежними.

## Сцена и ручное ревью в v16

В панели «Телеметрия» можно открыть ссылку Telegram, номер хода с решёткой или turn_id. Слева история чата из базы на момент просмотра, справа сохранённые запросы и видимые ответы моделей. Метка «Вне окна» относится к хвосту диалога. Источник мог попасть в запрос через память или инструмент. Для старого хода без снимков точное содержимое запроса неизвестно.

Снимки контекста и квитанции доставки записываются в разные таблицы. Для зачёта использованного воспоминания фоновый разбор сверяет цитату с доставленной репликой.

Очередь записывает сжатые фрагменты с дедупликацией. Подробные снимки группы хранятся до 14 дней, в личных сообщениях новые снимки не содержат переписку. При нехватке диска или превышении порога 1 ГиБ старые подробности сокращаются. Статистика и ручные оценки имеют срок 180 дней. Сроки относятся к телеметрии, у рабочей памяти чата свой жизненный цикл.

ИИ-оценку запускает владелец вручную. Для выгрузки служит команда `python scripts/ai_review_cli.py export --scenes`. Диапазон ограничивают `--after` (не включительно) и `--through` (включительно). При отправке отчёта через submit передают `reviewed_ids` или обе границы и точное число рассмотренных ходов. Отдельная оценка сцены не закрывает остальные ходы. Реакции, время и доставка служат свидетельствами, оценку качества выставляет экзаменатор.

```mermaid
flowchart LR
 A[Событие Telegram] --> B[Ход]
 B --> C[Запрос и видимый результат]
 B --> D[Квитанция доставки]
 C --> E[Сцена]
 D --> E
 E --> F[Ручное ревью]
```

См. [жизненный цикл](./telegram-turn-lifecycle.md) и [инструменты](./tools-sandbox-and-skills.md).

## Замкнутый цикл наблюдаемости, Omni-Gauntlet v2 и ИИ-Экзаменатора

```mermaid
flowchart TB
    TURN["Живой ход Славика (telemetry_scope + 6-фазный тайминг)"] --> TEL["SlavikTelemetry (gzip JSONL + ring 1500 + journald)"]
    TURN --> LEDGER["TurnLedger.record_llm_step"] -->|llm_call| TEL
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
    SB["Shadow Bench v12.0 (258 кейсов: A/B/C/D/F + Tier G Gauntlet + toster_archive + mashup_exam + artifact_qa)"] --> EVALDB

    TRACES --> WM{"Watermark: ≥25 ходов или ≥6 аномалий?"}
    WM -->|"да"| PACK["build_review_pack()"]
    PACK --> AG["ИИ-Экзаменатор (Antigravity: ai_review_cli.py + overlay-examiner)"]
    AG --> REVDB[("ai_reviews + eval_runs")]
    REVDB --> EVO["evolution_scoring.py (v9.6: 5 честных столпов 0..100 + скан монолитов)"]
    BENCH --> EVO
    EVALDB --> EVO
```

---

## Кэш основного хода и схемы инструментов (v41, W0)

В событии `llm_call` поле `static_sys_hash` обозначает статический промпт, а `prefix_hash` по-прежнему относится к собранному префиксу. `toolset_hash` учитывает порядок и форму схем после преобразования для провайдера. `wire_toolset_chars` измеряет длину JSON с `ensure_ascii=False` в символах. Без инструментов размер равен нулю. Совпадение хешей само по себе не подтверждает попадание в кэш.

Для текущего шага остаются `prompt_tokens`, `cached_tokens` и признак `cached_tokens_reported`. По [ходу](./telegram-turn-lifecycle.md) накапливаются `input_tokens` и `turn_cached_tokens`. Доля `cache_hit_ratio` равна отношению сумм. Если хотя бы для одного шага с входными токенами нет данных о кэше, `cache_usage_complete=false` и доля неизвестна. При нулевом знаменателе доля также неизвестна.

[Статический каталог](./tools-sandbox-and-skills.md) проверяется отдельно. В `tests/test_v410_w0_w11_batch_and_ledger.py` закреплены 56 схем до 30 464 символов, базовый Славик NSFW до 15 678 символов без стикеров и 16 персон в двух режимах до 18 500 символов с 12 стикерами.

## Слой 1: Сквозная телеметрия и 6-фазный Waterfall (`telemetry.py`, `db.py`, `diagnostics.py`)

1. **`telemetry_scope` (`telemetry.py`):** использует `contextvars` (`_CV_TURN_ID`, `_CV_CHAT_ID`, `_CV_USER_ID`, `_CV_MSG_ID`), чтобы сквозным образом склеивать события и биллинг всех подсистем с активным ходом. События пишутся в gzip-ротируемый JSONL (`25 МБ × 10`), кольцевой буфер `deque(maxlen=1500)` и `journald` с автоматическим редактированием секретов (`_REDACT_PATTERNS`).
2. **6-фазный Waterfall (`turn_traces.phases_json`):** в **v9.6** каждый завершённый ход сохраняет точный профиль времени в колонке `phases_json` (`db.py`): `pre_turn_db_ms`, `recall_ms`, `llm_ms`, `tools_ms`, `sandbox_boot_ms`, `sender_pacing_ms` и выбранный адаптивный `effort` (`none`/`low`/`medium`).
3. **Структурная сериализация шагов (`_serialize_steps_json`, `db.py#L725-L760`):** безопасно сжимает `steps_json` в пределах 24 КБ без обрыва JSON.
4. **Самодиагностика (`diagnostics.py:20-151`) и парсер расписаний (`time_parser.py:25-161`):** `DiagnosticsMonitor` пишет `turn_traces` (включая `phases_json`) и шлёт Embro DM-алерты (кулдаун 30 мин) при 3 подряд сбоях LLM или 3 ошибках Docker за 15 мин; русский парсер `UTC+5` вынесен в `time_parser.py` с реэкспортом.

---

## Слой 2: Биллинг и детектор «нерациональности без ошибок» (`slavik_bot/pricing.py`)

- **`estimate_usage_cost` (`pricing.py:12-215`):** считает USD/RUB по `DEFAULT_MODEL_PRICING` (включая `gpt-6.1-terra`, `gpt-6.2-sol` для `video_director` и `$0/$0` для `openrouter/stealth/tinsel-alpha`, курс по умолчанию `95 ₽/$`, настраивается через `pricing_config_json`).
- **`evaluate_turn_anomalies()` (`pricing.py:218-339`):** помимо `error`, `tool_error`, `duplicate_tool_call`, `high_steps`, кэш-калиброванного `token_burn`, `slow_turn`, `cache_drop`, `grounding_retry`, `broken_link`, `wasted_autonomy` и `heavy_tools_short_reply` (с исключением для асинхронных `generate_art`/`generate_sticker_set`), детектирует:
  - **`unbatched_serial_calls`** (`+12` к `anomaly_score`): ловит случаи, когда агент вызвал один и тот же батч-совместимый инструмент (`chat_inspect_image`, `web_inspect_image`, `web_search`, `web_image_search`, `chat_read_context`, `fetch_url`, `send_web_image`, `memory_open`) ≥2 раз подряд вместо одного батч-вызова;
  - **`batching_efficiency_pct` (`0..100%`)**: процент эффективности батчинга за окно.

---

## Слой 3: Аналитика дашборда и 5-столповая эволюция (`telemetry_analytics.py`, `evolution_scoring.py`)

### Метрики `compute_benchmark_payload()` (`telemetry_analytics.py#L640-L820`)
- **`waterfall_avg_ms`:** среднее время по 6 фазам хода для стекового графика на дашборде `telemetry.js`.
- **`sla_tiers`:** раздельные `p50 / p90 / p95` (с масштабом `0.50 / 0.90 / 0.95`) и средняя стоимость `₽` по трём классам сложности: `banter_0tool` (цель ≤3.5с), `lookup_light` (цель ≤9с), `heavy_sandbox` (цель ≤28с).
- **`cache_by_model`:** реальный `cache_hit_pct`, `avg_llm_ms` и расходы `₽` в разрезе каждой модели (`gpt-6.1-terra`, `deepseek-v4.1-flash`, `gpt-6.2-sol` и др.).
- **`memory_precision` и `chat_vibe`:** среднее число принятых фактов System 1 и пульс живого отклика (реакции/реплаи/удаления) по каждому чату.
- **Runtime Health и 1-клик промоушен (`panel/routers/telemetry.py#L724-L845`):** `GET /api/v2/telemetry/runtime-health` отдаёт состояние `SandboxWarmPool` (`warm_ready`, `warm_hits`, `avg_boot_ms`), свободное место на eMMC и объём `shadow_branches`; `POST /api/v2/telemetry/traces/{turn_id}/promote-case` в 1 клик превращает проблемный трейс из UI в постоянный кейс Shadow Bench; рядом на дашборде работает виджет «Здоровье провайдеров и лимиты CliProxy» (`GET /api/v2/providers/health`).
- **Examiner-якорь:** при наличии вердикта в `ai_reviews` итоговый `overall_index = 0.50 * runtime_index + 0.50 * examiner_score`; глобальные снапшоты (`chat_id=None`) пишутся при старте и каждый час в `main.py` с авто-GC просроченных >24ч shadow-веток.

### 5-столповая эволюция (`slavik_bot/evolution_scoring.py:1-406`)
Отслеживает эволюцию по пяти честным столпам (`0..100`):
1. **ИИ-Экзаменатор (`/30`)** — из `ai_reviews.overall_score`;
2. **Полигон и Тесты (`/25`)** — `10` от детерминированного Экзамена (21 проверка) + `15` от `shadow_bench`/`polygon`/`live` (с пропорциональным масштабированием покрытия для прогонов <10 кейсов);
3. **Память / Поиск (`/15`)** — живой `memory_graph`;
4. **Архитектура (`/15`)** — динамический скан `inspect_codebase_architecture()` (в `v12.0`: **`11.6/15`**, `71` тестовый файл, `45` модульных файлов);
5. **Надёжность / Опс (`/15`)** — живые `0.65 * core_llm + 0.35 * tools_grounding`.

---

## Слой 4: «Экзамен Славика» (21 проверка) и Shadow Bench (258 кейсов)

### Детерминированный Экзамен (`benchmark_suite.py#L76-L860` + `scripts/run_slavik_exam.py`)
Выполняет **21** нуль-токеновых проверок (плюс 6 опциональных `--live`) в изолированной временной SQLite:
1. `v96_50_tools_and_host_read_skill` — арсенал глобальных инструментов, классификация read-only и хостовый `read_skill` `<250мс` без Docker;
2. `v96_chat_sql_redteam_isolation` — строгий read-only `SELECT` по текущему чату и блокировка 4/4 атак (`settings`, `ATTACH`, `PRAGMA`, `WITH RECURSIVE`);
3. `v96_concurrent_wal_ro_recall_sla` — lock-free `recall_system1` через RO WAL-пул под конкурентной записью (`<80мс`);
4. `v96_batch_sheet_adaptive_effort_and_artifact_qa` — сборка контакт-листа Vision, `choose_adaptive_reasoning_effort` и детекция пустых/битых артефактов в `artifact_qa.py`.

### Откат к сообщению в v39.0

`prepare_case_db(context_mode="at_msg_id")` работает с копией. Граница задаётся идентификатором входного сообщения и, когда известно, его временем. Само сообщение в предысторию не входит. В режиме исторического воспроизведения `cut_history` применяет временную границу ко всем чатам.

Оба пути вызывают `rewind_sources`. Из копии исчезают более поздние эмоции, досье, связи, квитанции, состояния источников и снимки мира. Проверяется происхождение полей досье в `field_meta_json`. Наличие таблиц навыков и запусков проектов проверяется по схеме. Для каждого автора оставшиеся сообщения без признака бота дают максимальные ID, время и число записей. Позиция обработки портрета сбрасывается в ноль. Эта реконструкция ограничена сохранившейся историей, которая может включать догрузки.

```mermaid
flowchart LR
    A[Копия SQLite] --> B[Отсечение сообщений]
    B --> C[Удаление последующих состояний]
    C --> D[Пересчёт часов авторов]
    D --> E[Воспроизведение хода]
```

[Схема часов и квитанций](../reference/database-and-state.md) описывает отличие реконструкции от живого входа. Тесты `test_time_travel` проверяют оба пути и сохранность исходной базы.

### Shadow Branch Benchmark Engine v12.0 (`slavik_bot/shadow_bench/*`, **258 кейсов** + `scripts/mashup_bench.py`)
1. **Каталог из 258 кейсов (`benchmarks/cases/*.json`):**
   - `16` `tier_a_regressions.json` + `62` `review_regressions_2026_12.json` (живые регрессии), `58` `field_trials_golden.json`, `10` `tier_b_transfer.json`, `28` `tier_c_frontier.json`, `43` `implicit_tools.json`, `16` `omni_gauntlet_v2.json` (`--suite gauntlet`), `14` `toster_archive_exam.json` (архив стримов Тостера) и `5` `mashup_exam.json` (конвейер архивных мешапов + отдельный прогон `scripts/mashup_bench.py` с конфигурацией `benchmarks/mashup_pipeline.json`).
2. **Изоляция и пересылка артефактов:**
   - `shadow_bench/branch.py` использует CoW-клонирование `cp --reflink=auto` (с fallback на `shutil.copy2`) и schema-safe автосоздание чата;
   - `shadow_bench/mocks.py` перехватывает `InputMediaPoll` как `kind="poll"`, фильтрует русские метки `media_type` и поддерживает пересылку shadow-артефактов в Omni AI (`POST /api/v2/telemetry/shadow/branches/{branch_id}/forward`);
   - `shadow_bench/runner.py` отключает живой `bot.stream_moments = None` в shadow-ветках, передаёт `reply_to_msg_id` только на первом ходе (`turn_idx == 0`) и прокидывает `trigger_media` в `_shadow_gate_event`;
   - `shadow_bench/artifact_qa.py` проверяет доставленные PNG/JPG/GIF/MP4/OGG/PDF/DOCX/XLSX на структурную целостность.

---

## Связанные страницы
- [Агентные инструменты (54), батчинг, StreamMoments и песочница](./tools-sandbox-and-skills.md)
- [Жизненный цикл хода в Telegram, контекст и антибан-доставка](./telegram-turn-lifecycle.md)
- [Веб-панель управления и REST API](../reference/web-panel-and-api.md)
- [Технический долг, архитектурные риски и дорожная карта](../governance/tech-debt-risks-and-roadmap.md)
