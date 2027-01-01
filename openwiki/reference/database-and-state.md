---
type: "Справочник"
title: "База данных, схемы и состояние"
description: "Уровень 4: модель данных slavik.db (db.py, db_schema.py, db_art_music.py, memory_engine/schema.py, stream_moments.py, art_lessons.py, flight.py), таблицы Art Pipeline 10/10 (art_specs, art_attempts, art_visual_forms, art_job_state, art_series_pages), миграции MIGRATIONS, vec_index, блокировки и history_sync.py."
tags:
  - reference
  - database
  - sqlite
  - migrations
  - state-management
  - history-sync
  - fts5
verified:
  - by: openwiki/0.9.0
    at: 2027-01-01T13:54:57.935Z
sources:
  - id: openwiki-source-66ffd4ea43830d2c17e6f016
    resource: repo://slavik_bot/art_core.py
  - id: openwiki-source-cc6951d0364f1e532c5439ca
    resource: repo://slavik_bot/db_art_music.py
  - id: openwiki-source-5f215a35b2e172c15e47709e
    resource: repo://slavik_bot/db_base.py
  - id: openwiki-source-1eb8023dd06821fcdced381a
    resource: repo://slavik_bot/db_chats.py
  - id: openwiki-source-252b243ba5222ff5ca8b8a1c
    resource: repo://slavik_bot/db_core.py
  - id: openwiki-source-4c5e0337e9fe13967cf231e2
    resource: repo://slavik_bot/db_lore.py
  - id: openwiki-source-f43d4f9cb9f48ed2a271d3ea
    resource: repo://slavik_bot/db_messages.py
  - id: openwiki-source-904ae15c41623060e91934ba
    resource: repo://slavik_bot/db_quotas.py
  - id: openwiki-source-c11bee1ab9dae3491ec1dfb7
    resource: repo://slavik_bot/db_schema.py
  - id: openwiki-source-cefd92b41a24bed21929f0c3
    resource: repo://slavik_bot/db_vault.py
  - id: openwiki-source-2cc2d0c7e0978fbfc81bad3a
    resource: repo://slavik_bot/db.py
  - id: openwiki-source-87fcf91706835f3f4393ae2d
    resource: repo://slavik_bot/dm_bridge.py
  - id: openwiki-source-1064d04439b23cf047f17fd5
    resource: repo://slavik_bot/emotion_engine.py
  - id: openwiki-source-83494e55345253327c7f048d
    resource: repo://slavik_bot/flight.py
  - id: openwiki-source-b69d73c61ccdd8e4b4d07f38
    resource: repo://slavik_bot/history_sync.py
  - id: openwiki-source-6737f2fd205ac68413a78e92
    resource: repo://slavik_bot/memory_engine/engine.py
  - id: openwiki-source-00df8ed2c7429bfaf2d03e90
    resource: repo://slavik_bot/memory_engine/maintenance.py
  - id: openwiki-source-5663e8e12a27a81f1d3e77c6
    resource: repo://slavik_bot/memory_engine/schema.py
  - id: openwiki-source-95400467329b6672a78443a9
    resource: repo://slavik_bot/memory_engine/visual_memory.py
  - id: openwiki-source-55f3fec8b3de84c3e8f9802c
    resource: repo://slavik_bot/project_store.py
  - id: openwiki-source-c67887ae62397db95336ddd0
    resource: repo://slavik_bot/shadow_bench/branch.py
  - id: openwiki-source-bd25647f2375598e5337e0a6
    resource: repo://slavik_bot/shadow_bench/history.py
  - id: openwiki-source-19974d201beaa2d963c6e1d7
    resource: repo://slavik_bot/telemetry.py
  - id: openwiki-source-b585ceaaa495a00cfb569ca2
    resource: repo://tests/test_v390_wave4a_project_runtime_governor.py
  - id: openwiki-source-fa5cf57af13032f516c18c2a
    resource: repo://tests/test_v400_wave2_dm_and_helium_fallback.py
generated: { by: "antigravity", at: "2027-01-01T13:54:57.935Z" }
---

# База данных SQLite, миграции, бэкапы и синхронизация истории

Таблица emotion_state хранит состояние по ключу chat_id и user_id. Сброс повышает revision. При переключении профиля очищаются значения эмоций и временное состояние. Для чтения исходных записей лора предусмотрен raw, чтобы редактор сохранял ручные изменения независимо от активного канона.

Горячие чтения настроек и недавней переписки используют `ro_conn`. При разборе задержек отдельно учитывайте ожидание подключения, поиск и время сетевого эмбеддинга S1. Одно значение `recall_ms` не разделяет эти составляющие.


> **Аналогия:** вся долговременная память, настройки, квоты, медиа-индекс и телеметрия Slavik Bot живут в одном файле `data/slavik.db` в режиме `WAL` (Write-Ahead Logging) — как единый защищённый журнал-реестр с отдельным окошком для быстрых чтений и очередью с одним окном для записей (`_write_lock`). Рядом на диске лежат только тяжёлые файлы: бинарники Медиа-сейфа, сжатые JSONL-архивы событий, дневная повестка и рабочие каталоги Docker-песочницы.

---

## Общая конфигурация SQLite и модульная структура `Database` (`db.py`, `db_schema.py`, `db_base.py`, `db_core..db_vectors`)

После модульного разреза `v40.5 W5` класс `Database` организован как тонкий 46-строчный фасад в `slavik_bot/db.py` (`Database.__module__ == "slavik_bot.db"`, строго без подпакета `slavik_bot/db/` ради сохранения AST-стража `test_h1_static_ast_signatures`):
- `slavik_bot/db_schema.py` — чистые `SCHEMA_SQL` и `MIGRATIONS` (байт-в-байт).
- `slavik_bot/db_base.py` — общие хелперы, `IngressReceipt`, `_MESSAGE_UPSERT`, `_serialize_steps_json`, `_RollbackSafeWriteLock`.
- 16 плоских наследуемых слоёв: `db_core.py`, `db_chats.py`, `db_messages.py`, `db_quotas.py`, `db_stickers.py`, `db_lore.py`, `db_solutions.py`, `db_vault.py`, `db_art_music.py`, `db_social.py`, `db_agenda.py`, `db_personas.py`, `db_vectors.py`, `db_games.py`, `db_traces.py`, `db_usage.py`.

При подключении `Database.connect()` (`slavik_bot/db_core.py#L143-L238`) настраивает соединение:
- `PRAGMA journal_mode = WAL` (одновременное чтение без блокировки записи)
- `PRAGMA busy_timeout = 10000` (и `5000` в `SCHEMA_SQL`)
- `PRAGMA synchronous = NORMAL`, `PRAGMA temp_store = MEMORY`, `PRAGMA cache_size = -8000` (~8 МБ)
- **Unicode `lower()` UDF (`db.py:619`):** встроенный `LOWER()` в SQLite не умеет в кириллицу — при открытии соединения (и в собственном WAL-соединении `MemoryEngine._own_conn`) регистрируется Python-функция `lower(s)` для корректного поиска по русским именам и тегам.

---

## Ключевая ER-диаграмма ядра `slavik.db`

```mermaid
erDiagram
    CHATS ||--o{ MESSAGES : "хранит историю"
    CHATS ||--o{ CHAT_PEOPLE_DIRECTORY : "часы авторов"
    CHATS ||--o{ MEMORY_SOURCE_STATE : "состояния источников"
    CHATS ||--o{ DELIVERY_RECEIPTS : "квитанции отправок"
    CHATS ||--o| CHAT_SUMMARIES : "сжатое саммари"
    CHATS ||--o{ SUBSCRIPTIONS : "тарифы участников"
    CHATS ||--o{ USAGE_DAILY : "суточные счётчики"
    CHATS ||--o{ CHAT_BUDGET_DAILY : "дневной бюджет"
    CHATS ||--o{ MEMORY_ITEMS : "scope_chat_id"
    CHATS ||--o| MEMORY_SNAPSHOTS : "кэш-снимок мира"
    CHATS ||--o{ VEC_INDEX : "768d векторы"
    CHATS ||--o{ TURN_TRACES : "трейсы ходов"
    CHATS ||--o{ MODEL_USAGE_LOG : "расходы моделей"
    CHATS ||--o{ CHAT_FEDERATION_LINKS : "федерация Eq.5"

    MEMORY_ITEMS ||--o{ MEMORY_EVIDENCE : "доказательства L0"
    MEMORY_ITEMS ||--o{ MEMORY_ITEM_PEOPLE : "связанные люди"
    MEMORY_ITEMS ||--o| SITUATION_DETAILS : "нагрев Eq.3"
    MEMORY_ITEMS ||--o| PORTRAIT_DETAILS : "вектор отношений"
    MEMORY_ITEMS ||--o{ MEMORY_EDGES : "граф Eq.2"
    MEMORY_ITEMS ||--o{ MEMORY_VERIFIED_USES : "реальные использования"

    VEC_INDEX ||--|| VEC_FTS : "синхронный rowid FTS5"
    EVAL_RUNS ||--o{ EVAL_CASE_RESULTS : "сценарии экзамена"
    TURN_TRACES ||--o{ DECISION_LOG : "turn_id"
    TURN_TRACES ||--o{ CHAT_FEEDBACK : "turn_id"
```

---

## Логические группы таблиц (`db.py`, `memory_engine/schema.py`, `stream_moments.py`)

Схема разделена на базовую схему `SCHEMA_SQL` (`slavik_bot/db.py#L80-L647`), схему Памяти 3.0 / RefEngine `MEMORY3_DDL` (`slavik_bot/memory_engine/schema.py#L12-L331`) и таблицы нарезатора стримов `media_sources` / `media_transcripts` (`slavik_bot/stream_moments.py#L55-L85`, создаются и обновляются строго под `db._write_lock`):

### 1. Конфигурация, чаты и сообщения (`db.py`)
| Таблица | Назначение |
| :--- | :--- |
| `settings` | Глобальные KV-настройки рантайма (32 управляемых ключа панели: модели `chat_model`, `aux_model`, `vision_model`, `video_model`, `video_director_model`, `video_director_effort`, `dream_model`, `afterthought_model`, `domain_study_model`, `image_model`, `browser_agent_model`, дуэт `style_coach_enabled`, `style_coach_mode`, `style_coach_model`, `style_consult_model`, `style_post_tool_enabled`, `style_coach_intensity`, `style_coach_prompt`, автономные флаги `visual_qa_enabled`, `art_concepts_enabled`, `art_lessons_enabled`, `self_growth_enabled`, `custom_llm_*`, плюс внутренние `tier_specs_json`, `pricing_config_json`, `cliproxy_management_password` — секреты фильтруются через `SECRET_SETTINGS`). |
| `chats` | Полная конфигурация каждого чата: режимы ответов (`reply_mode`, `allow_mentions`, `allow_spontaneous`, `allow_context_ai`, `context_reply_threshold`, `context_reply_cooldown_sec`), бюджеты и `strict_hard_limits`, оверрайды моделей/персоны/голоса, права (`allow_nsfw`, `allow_tg_links`, `allow_sandbox`, `sandbox_owner_only`, `dream_enabled` по умолчанию `0`, **`afterthought_enabled`** по умолчанию `0` — тумблер батч-рефлексии «Послевкусие» `v13`). |
| `messages` | Локальный архив сообщений Telegram (до `max_stored_msgs_per_chat = 25000` на чат, поддержка `thread_id` форумов, `reactions_json` для `get_top_liked_bot_replies()`; индексы по `(chat_id, ts)`, `(chat_id, msg_id)`, `(chat_id, thread_id, ts)`, `(chat_id, sender_id, ts)`, `(chat_id, media_type, ts)`). |
| `chat_summaries` | Сжатая память чата (`rolling_summary`), `last_summarized_msg_id` и `daily_pulse` / `pulse_date`. |
| `personas`, `lore` | Пресеты персон (6 встроенных + кастомные с `voice_id`/`tts_provider`) и база локального/личного лора (`kind='community'` vs `kind='self'` для `self_*`/`self_note_*`, ранжированный поиск `search_lore()` с 3-буквенными русскими стеммами, границами слов, взвешиванием по `focus_text` и поддержкой `cooldown_slugs`). |
| `ignored_users`, `agenda_items` | Чёрный список по `user_id`/`username` и напоминания (`ping_at`, `recurrence`, `thread_id`). |
| `game_sessions`, `game_scores`, `skill_drafts` | Активные партии 4 игр чата, лидерборды и черновики Skills Forge на модерацию. |

### 2. Квоты и лимиты (`db.py`)
| Таблица | Назначение |
| :--- | :--- |
| `subscriptions` | Тарифные планы участников (`tier`, `expires_at`, `bonus_msg`, `bonus_art`) по `(chat_id, user_id)`. |
| `usage_daily` | Суточные счётчики `msg_used`, `art_used` и одноразовые флаги предупреждений `warned_msg`, `warned_art`. |
| `usage_window` | Скользящее окно событий для 5-часового лимита (чистится старше 48 часов). |
| `chat_budget_daily` | Суточный общий бюджет чата (`msg_used`, `art_used`, `extra_msg`, `extra_art`, `last_art_ts`, `warned_chat`). |

### 3. Медиа, стикеры, векторный поиск и RefEngine (`db.py` + `schema.py`)
| Таблица | Назначение |
| :--- | :--- |
| `stickers`, `media_vault` | Каталог сохранённых стикеров (`InputDocument`) и Медиа-сейф чата (`file_path`, `dhash`, `source_kind` manual vs generated, `vision_desc`). |
| `media_safety_cache` | Персистентный кэш `MediaEgressGate` по `sha256` и 64-битному `dhash` (для статических фото). |
| `vec_index` + `vec_fts` (FTS5) | Гибридный индекс `HybridVectorMemory`: 768d `float16` BLOB-векторы (`gemini-embedding-2`) по `kind` (`msg`, `memory_item`, `vault`, `sticker`, `gif`) с синхронным `vec_fts.rowid == vec_index.id`; короткий шум в `msg` пишется в `vec_fts` локально без векторного вызова API (`is_worth_msg_embedding`), остальные записи сбрасываются 30-сек батчами до 48. |
| `visual_entities`, `visual_sightings`, `art_lessons`, `media_ocr_index`, `media_ocr_fts` (FTS5) | Реестр визуальных сущностей RefEngine 2.0, локальные наблюдения внешности (`visual_sightings`), опциональные ночные уроки артов (`art_lessons` в `art_lessons.py#L28`) и раздельный поиск по `caption_text` / `ocr_text` / `visual_desc`. |
| `art_specs`, `art_attempts`, `art_visual_forms`, `art_job_state`, `art_series_pages` (`db_schema.py#L573-L614`, `db_art_music.py`) | Таблицы Art Pipeline 10/10 (Waves 1–4): полные версионируемые спецификации `ArtSpecV2` (`spec_json` отдельно от фактических наблюдений `observed_json` без обрезки `cast`/`checklist`), журнал попыток всех стадий `art_attempts` (директор, рендер, QA, ремонт с полным `qa_report_json`), реестр отдельных визуальных форм участников `art_visual_forms` (с изоляцией по `scope_chat_id`), устойчивые состояния жизненного цикла `art_job_state` (предотвращают повторную отправку при рестарте) и версионирование страниц серий `art_series_pages`. В `art_generations` сняты узкие усечения (`raw_request[:12000]`, `scene_prompt[:24000]`, `ref_notes[:6000]`, `qa_verdict[:1600]`, структурный `plan_json`), кэш нативных оригиналов расширен до `250 файлов / 500 МБ` (`art_core.py#L40-L41`), а каскадное стирание исходников и чатов в `flight.py#L685-L715` очищает все пять таблиц. |
| `artifact_versions` | Версионирование графиков/файлов из `python_repl` с рецептом кода для точечных правок. |
| `media_sources`, `media_transcripts` (`stream_moments.py`) | Каталог проиндексированных видео/стримов (`source_key`, `chat_id`, `status`) и 600-секундных STT-срезов с изоляцией по `chat_id` и записью под `db._write_lock`. |

### 4. Память 3.0, граф, федерация и приватность (`memory_engine/schema.py`)
| Таблица | Назначение |
| :--- | :--- |
| `memory_items` + `memory_fts_v3` (FTS5) | Версионированное каноническое хранилище L1/L2/L3/experience и **`family='self'`** (в `v13` сюда перенесена автобиография `self_evolution` со стабильным головным ID `E-<id> == M-<id>` и `superseded`-историей) с уникальным активным слотом `idx_mem_items_active_slot`, композитным индексом `idx_mem_items_scope_status_fam` (`schema.py:71`) и индексированным по `scope` FTS5. |
| `memory_evidence`, `memory_derivations`, `memory_item_people`, `entity_aliases` | Двунаправленный журнал доказательств L0, происхождение L1↔L2↔L3, привязка всех упомянутых людей с композитным индексом `idx_mem_people_item_uid` (`schema.py:117`) и алиасы участников. |
| `situation_details`, `portrait_details`, `memory_edges` | Типизированные расширения: Eq. 3 `heat`/`stage`, L3-вектор отношений (`respect`, `trust`, `friction`, `stage` для гистерезиса стадий отношений) и ассоциативные рёбра графа (`active`, `suppressed_by_admin`). |
| `relationship_events`, `dream_logs` | Расширено в `v13` (`schema.py#L157-L180`, `engine.py#L450-L471`): `relationship_events` хранит парные эпизоды с опорами `slavik_action`, `human_reaction`, `unresolved_note`, `reaction_msg_id`, `evidence_kind`, а также **`turn_id`**, **`bot_msg_ids_json`**, **`refs_json`**, **`author`** (`slavik` / `slavik_afterthought` / `dream` / `code` / `extractor` / `legacy`) и **`status`** (`accepted` / `candidate` / `archived`). Индекс `idx_rel_events_chat_user_status` создаётся строго после `ALTER TABLE`-миграций в `MemoryEngine.ensure_schema()` (защита от `no such column: status` на существующих БД). `dream_logs` — журнал ночных «Снов». |
| `memory_media_links`, `sent_media_log` (`v13`) | Добровольная визуально-стикерная память (`schema.py#L428-L454`): `memory_media_links(item_version_id, scope_chat_id, media_source, media_key, role_in_memory, created_at)` связывает `memory_items` с `sticker`/`gif`/`vault`/`chat_msg`/`art_gen`/`visual_entity` (с индексом `idx_mem_media_scope` для `~0.05 мс` пречека в System 1 и **retention-pin** в `db.rotate_chat_auto_gallery()`, защищающим связанные `auto_photo`/`auto_sticker` от ротации); `sent_media_log(chat_id, msg_id, media_source, media_key, turn_id, created_at)` хранит карту доставленных медиа на диске (переживает рестарты, чистится старше 60 дней). |
| `memory_epochs`, `memory_erasure_fences` | Монотонные эпохи `(chat_id, user_id)` и нестираемые барьеры GDPR `forget_user`. |
| `memory_policy`, `memory_snapshots`, `memory_jobs`, `memory_verified_uses`, `memory_null_calibrations` | Наследуемая политика чата (`legacy`/`lite`/`pro`/`ultra`), кэш-стабильные снимки мира, очередь System 2, журнал реальных использований и калибровка «нулевых» максимумов Eq. 1. |
| `chat_federation_links`, `chat_window_state` | Связи кросс-чат федерации Eq. 5 (`chat_a < chat_b`, `auto`/`linked`/`blocked`) и монотонный якорь `anchor_msg_id` скользящего окна диалога. |

### 5. Наблюдаемость, биллинг, экзамены и ИИ-Оценщик (`db.py`)
| Таблица | Назначение |
| :--- | :--- |
| `audit_log` | Операционный аудит-лог (безопасность медиа, события системы). |
| `turn_traces` | Пошаговые трейсы ходов (`steps_json` сериализуется структурно через `_serialize_steps_json` в `db.py:602` без обрезки JSON, токены, кэш, `reasoning_tokens`, `recall_ms`/`llm_ms`/`tools_ms`, `cost_usd`/`cost_rub`, `flags_json`, `anomaly_score`, `efficiency_json`, `bot_version`). |
| `decision_log`, `chat_feedback` | Полный журнал решений `Decision-1` (с `input_state`) и обратная связь чата (реакции, реплаи, `[SILENT]`, самоудаления). |
| `model_usage_log` | Универсальный биллинг каждого вызова LLM/Decision/Embeddings/Art (`cost_usd`, `cost_rub`, `subsystem`, `bot_version`). |
| `benchmark_snapshots` | Исторические часовые, стартовые и постревью снапшоты `Slavik Index` для графика трендов. |
| `eval_runs`, `eval_case_results`, `ai_reviews` | Результаты прогонов «Экзамена Славика» и вердикты ИИ-Оценщика (Antigravity) с `from_trace_id..to_trace_id` watermark. |
| `task_runs`, `trace_spans`, `trace_blobs`, `context_snapshots`, `delivery_receipts`, `review_coverage`, `scene_evaluations`, `trace_sources`, `recorder_stats` (`flight.py`) | Бортовой самописец (`flight.py#L21-L45`): дедуплицированные сжатые снимки артов/контекста, подтверждённые квитанции доставки по темам форума и связь фоновых заданий с породившим ходом. |

---

## Инициативные ЛС в v40.0

[Исполнитель `send_dm`](../mechanisms/telegram-turn-lifecycle.md) резервирует одну запись `dm_turns` на пару `(target_uid, root_key)`. Индекс `idx_dm_turns_target_ts` связывает адресата со временем начала хода. Текст, пересылки и вложения одного вызова расходуют один ход.

`reserve_dm_turn` под `_write_lock` в транзакции `BEGIN IMMEDIATE` проверяет повтор ключа и серию без ответа за 12 часов. После двух ходов следующий доступен только владельцу как адресату. Сообщение адресата в ЛС закрывает предыдущие ходы. Время хода определяется по первой подтверждённой доставке, до неё используется время резерва. Старые сообщения `proactive_dm` без группы квитанций учитываются отдельно, если они не дублируют первую доставку хода.

```mermaid
flowchart TD
  R["reserved"] -->|Есть подтверждённый ID| P["Запись части и квитанции"]
  P -->|Всё доставлено| S["sent"]
  P -->|Часть отклонена| A["partial"]
  R -->|Подтверждённый отказ до доставки| D["Освобождение ключа"]
  R -->|Исход неизвестен| U["uncertain"]
  P -->|Следующая отправка без подтверждения| U
```

При первом подтверждении создаётся или открывается чат ЛС. `record_dm_part` сохраняет первые `first_msg_id` и `first_sent_at`, отдельное сообщение и квитанцию с общим для пакета `delivery_group_id`. Состояние `uncertain` сохраняет ключ от повторной отправки. Резервирование и обслуживание удаляют записи старше семи суток, а `forget_user` удаляет записи по адресату.

## Автоматические миграции

При открытии базы `Database.connect()` создаёт недостающие таблицы и индексы. `_apply_migrations()` сверяет `MIGRATIONS` с `PRAGMA table_info`. Для справочника участников используется общий `ensure_source_schema`, доступный до первого запуска `MemoryEngine`. Схема `flight` создаётся до общих миграций. Столбец `delivery_receipts.delivery_group_id` с пустой строкой по умолчанию проверяет `_apply_migrations`, остальные дополнительные поля квитанции проверяет `flight.bootstrap`. Повторное открытие существующей базы проверяет `test_legacy_upgrade_twice`.

### Источники и квитанции v39.0

| Объект | Правило записи |
| --- | --- |
| `messages` | Первая ревизия равна 1. Изменение текста или подписи увеличивает `content_rev`, более ранняя правка отсеивается по `edit_ts`. Сохранение описания медиа не увеличивает ревизию. Одиночная запись и пакет истории используют общий UPSERT с защитой правок и стёртых источников. |
| `chat_people_directory` | У живого автора в чате растут `last_msg_id`, `last_msg_ts` и `msg_seq` при новом ID и неубывающем времени. `portrait_cursor` хранится отдельно. Догрузка и обновление имени не продвигают часы. |
| `memory_source_state` | Состояние создаётся при записи свидетельства, правке или стирании. `memory_evidence.content_rev` отражает ревизию найденного сообщения. |
| `delivery_receipts` | Ключом служит пара чата и ID отправки. Повторный UPSERT обогащает квитанцию сведениями о теме, подтверждении, заказчике, операции, источнике, виде, группе и ревизии. Пустая запись не сбрасывает подтверждение. |
| `sent_media_log` | Это связь отправленного сообщения с визуальным объектом. Адресное стирание учитывает автора, сообщение и источник доставки. |

[Живой вход](../mechanisms/telegram-turn-lifecycle.md) передаёт квитанцию серии в оперативную память. [Каскад приватности](../mechanisms/memory-3-and-graph.md) разделяет запись барьера и внешнюю очистку. [Исторический стенд](../mechanisms/observability-exams-and-ai-reviewer.md) пересчитывает часы в копии базы.

### Проекты v39.0, волна 4A

Общая миграция создаёт `project_runs` и индексы по состоянию со сроком аренды и по чату с временем обновления. В строке проекта хранятся заказчик, тема, исходное сообщение, ревизии, аренда, попытка шага и JSON с заданием, заметками, контрольной точкой, артефактами, доставкой и областью приватности.

`ProjectStore` сериализует запись через `_write_lock` и `BEGIN IMMEDIATE`. Захват аренды увеличивает поколение. Запись шага проверяет ID проекта, владельца, поколение, текущий шаг, номер попытки, срок и состояние. Продление обновляет только времена. Пара сообщения и ревизии отличает повтор заметки от правки.

```mermaid
flowchart TD
  A[Контрольная точка] --> B{Все заметки учтены?}
  B -->|Нет| C[Перепланирование]
  C --> A
  B -->|Да| D[prepared]
  D -->|Повторная проверка перед отправкой| E[sending]
  E -->|Есть ID Telegram| F[confirmed и delivery_receipts]
  E -->|Исход неизвестен при истечении аренды| G[uncertain]
  E -->|Подтверждённая ошибка| H[failed]
```

После сбоя `recover` обрабатывает истёкшие аренды. Отправка в `uncertain` исключена из автоматического повтора. Подтверждённый финальный текст завершает проект без дочерних задач при совпадении ревизий. Контрольная точка хранит факты восстановления. Полномочия заново определяет [исполнитель](../mechanisms/tools-sandbox-and-skills.md).

[Стирание данных](../mechanisms/memory-3-and-graph.md) учитывает заказчика и субъектов в `privacy_scope_json`. При откате истории на стенде Shadow учитываются исходное сообщение, ссылки `origins` и временная граница.

## Синхронизация истории (`history_sync.py`) и приватные бэкапы (`export_chat_context`)

1. **Пакетная дозагрузка без обрезки (`db.py#L971-L1105`, `history_sync.py#L128-L404`):**
   - `save_message(..., prune: bool = True)` и пакетный `save_messages_batch(rows)` позволяют `sync_history_range()` и `ensure_history_coverage()` записывать исторические окна атомарно под `db._write_lock` **без обрезки старых строк** и без сетевых `await` внутри блокировки.
   - `ensure_history_coverage()` держит общий монотонный дедлайн, корректно стартует старые окна с `until_ts = min(min_ts, need_until)`, дозагружает хвостовой провал после простоя бота (`tail_until = None` при синхронизации до `now`), останавливается по circuit-breaker на `FloodWaitError`, пробрасывает `owner_id` для ручных сообщений владельца и кэширует подтверждённо пустые «дыры» удалённых сообщений в `_EMPTY_HOLES_CACHE` (TTL 6ч).
2. **Атомарный off-loop бэкап контекста (`db.py#L1482-L1545`):**
   - `export_chat_context(chat_id)` выгружает сообщения/память чата в `data/backups/`, выполняя `json.dumps` + `gzip.compress`, создание директории `0o700` и атомарный `os.replace` временного файла с правами `0o600` (только владелец) целиком внутри одного `asyncio.to_thread()`, не блокируя event loop. Вызывается автоматически перед очисткой как из `/славик сброс`, так и из веб-панели (`POST /api/chats/{id}/reset`).

---

## Блокировки, конкурентность и политика очистки

### Иерархия блокировок (критично против дедлоков!)
В процессе действуют три уровня синхронизации вокруг БД:
1. **`Database._vec_lock`** — сериализует операции с `vec_index` + `vec_fts`.
2. **`Database._write_lock`** — сериализует все транзакции записи в `slavik.db` (как через `db.conn`, так и через выделенное WAL-соединение `MemoryEngine._own_conn`).
3. **Строгий порядок захвата:** везде в `db.py` (`save_message`, `update_message_text`, `delete_messages_by_ids`, `rotate_chat_auto_gallery`, `delete_media_item`, `upsert_vec_item`) и `vector_memory.py:124-125` сначала берётся **`_vec_lock`**, и только внутри него — **`_write_lock`**. Все runtime-методы записи `Database` (включая `set_setting`, `upsert_chat`, `update_chat`, квоты, атомарный `adjust_user_bonus`, стикеры, лор, `media_vault`, игнор, напоминания, персоны, `log_audit`, `save_media_safety_cache`, игры и черновики скиллов) выполняются под `self._write_lock`. Нарушение порядка `_vec_lock → _write_lock` или рекурсивный повторный захват `asyncio.Lock` вызывает дедлок event loop!

### Почасовая очистка `prune_old_records()` (`db.py:2045-2085`)
Вызывается каждый час из `main.py` (`maintenance_loop`), чтобы `slavik.db` не разрасталась бесконечно:

| Таблица | Политика удержания |
| :--- | :--- |
| `usage_window` | Последние **48 часов** |
| `agenda_items` (завершённые) | Последние **30 дней** (активные `pending` не трогаются) |
| `audit_log`, `turn_traces` | Последние **5 000** записей |
| `decision_log`, `chat_feedback` | Последние **20 000** записей |
| `model_usage_log` | Последние **50 000** записей |
| `benchmark_snapshots` | Последние **3 000** записей |
| `eval_runs` (+ каскадно `eval_case_results`) | Последние **200** прогонов |
| `messages` | До `max_stored_msgs_per_chat = 25 000` на чат (обрезка при записи) |

### Вне-БД состояние на диске (`data/`) и в RAM
- **Диск:** `data/slavik.session` (Telethon), `data/logs/slavik_events.jsonl` + до 10 `.gz` архивов (до 25 МБ каждый), `data/media_vault/` (сохранённые фото/стикеры/арты), `data/browser_files/` (временный actor-scoped пул скриншотов и скачиваний Camofox/`browser_agent`, TTL 30 мин, лимит 250 МБ), `data/outbox/<id>.json` + `done/`/`failed/` (отложенная доставка видео `media_outbox.py`), `data/daily_life/YYYY-MM-DD.json` (повестка дня `LivingEngine`), `data/sandbox/chat_<id>[_owner]/` (рабочие директории Docker, вкл. `*_clips.json` и `mashup_manifest.json`), `data/cache/` (кэш стикерпаков `RefEngine`, `archive_words/picks.json` и `bad_speakers.json`).
- **RAM (сбрасывается при рестарте):** кольцевой буфер телеметрии (`1 500` событий), `BrowserAgentManager.jobs` (активные и недавние фоновые задачи DeepSeek браузер-субагента, до 40 записей), очередь микро-батча `HybridVectorMemory._pending_embed_batch` и кэш query-векторов (`1 024` ключей, TTL `3 600 с`), `_own_msgs` в `AntiBanSender`, `_img_safety_cache`, кэш `FishVoiceCatalog`, `_user_inflight` и `_chat_locks`, матрицы `LocalStaticDenseIndex` и RAM-кэши System 1 в `MemoryEngine`.

---

## Последствия изменений схемы БД и миграций

> [!WARNING]
> 1. **Только аддитивные миграции:** добавляя колонку в `SCHEMA_SQL`, **обязательно** добавляй её же в `MIGRATIONS`, иначе на существующей продовой `data/slavik.db` на Кубике новая колонка не появится и запросы упадут с `no such column`.
> 2. **Операция `update_chat()` (`db.py:751-785`):** список `allowed` в `update_chat()` фильтрует поля белым списком — новая колонка в таблице `chats` не будет сохраняться из Web Panel, пока её не добавить одновременно в `SCHEMA_SQL`, `MIGRATIONS`, `update_chat.allowed` и `ChatUpdateReq` в `web_panel.py`.
> 3. **GDPR `forget_user()`:** любая новая таблица с персональными данными или телеметрией по `user_id` должна очищаться внутри `MemoryEngine.forget_user()`, иначе упадёт сценарий #5 «Экзамена Славика».
> 4. **Бэкап перед опасными изменениями:** для горячего бэкапа WAL-базы используй встроенный `MemoryEngine.verified_online_backup(dest_dir)` (через SQLite online backup API), а не простое копирование файла во время записи.

---

## Связи с другими подсистемами

- [Глобальная архитектура и карта подсистем](../architecture/system-map.md)
- [Память 3.0, ассоциативный граф и гибридный поиск](../mechanisms/memory-3-and-graph.md)
- [Телеметрия, биллинг моделей, «Экзамен Славика» и ИИ-Оценщик](../mechanisms/observability-exams-and-ai-reviewer.md)
- [Веб-панель и API](./web-panel-and-api.md)
- [Техдолг, риски и дорожная карта](../governance/tech-debt-risks-and-roadmap.md)

---

## Подтверждённые факты, наблюдения и рекомендации

### Подтверждённые факты
- В `slavik.db` определены базовые таблицы `SCHEMA_SQL`, таблицы Памяти 3.0 / RefEngine `MEMORY3_DDL` (вкл. 3 FTS5-индекса `vec_fts`, `memory_fts_v3`, `media_ocr_fts`) и таблицы `media_sources`/`media_transcripts` из `StreamMoments`.
- `Database._apply_migrations()` автоматически применяет **79** инкрементальных добавлений колонок (включая `chats.dream_enabled` и `chats.afterthought_enabled`) и проверяет 1-в-1 соответствие `vec_fts.rowid == vec_index.id`.
- `Database.rotate_chat_auto_gallery()` (`db.py#L2517-L2565`) защищает retention-pin запросом `NOT EXISTS (... memory_media_links ...)` все `auto_photo`/`auto_sticker`, привязанные к активным личным воспоминаниям Славика.
- `Database.prune_old_records()` ограничивает рост журнальных таблиц ежечасно, а `save_messages_batch()` в `history_sync.py` сохраняет исторические окна без обрезки старых строк.
- 100% runtime-методов записи `Database` и `StreamMoments` сериализуются через `self._write_lock`, а `export_chat_context()` создаёт приватные `.json.gz` бэкапы (`0600`) вне event loop через `asyncio.to_thread()`.

### Наблюдения и техдолг
- После `v40.5 W5` монолит `slavik_bot/db.py` (7 703 строки) разбит на 46-строчный фасад, `db_schema.py`, `db_base.py` и 16 плоских наследуемых слоёв без создания подпакета `db/`, с полным сохранением `SCHEMA_SQL`, `MIGRATIONS`, `_RollbackSafeWriteLock` и порядка блокировок `_vec_lock → _write_lock`.

### Рекомендации
- При добавлении нового поля в таблицу `chats` всегда проверять 4 точки синхронизации: `SCHEMA_SQL`, `MIGRATIONS`, `Database.update_chat().allowed` и `ChatUpdateReq` в `web_panel.py`.
- Перед ручной правкой `data/slavik.db` на Кубике всегда делать онлайн-снимок через `MemoryEngine.verified_online_backup()` или кнопку бэкапа в панели.
