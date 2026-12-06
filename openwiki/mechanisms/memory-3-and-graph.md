---
type: "Механизм"
title: "Память 3.0, ассоциативный граф и гибридный поиск"
description: "Уровень 3: устройство Cognitive Memory 3.0 (System 1 и System 2, формулы Eq.1–Eq.5, граф связей, портреты, федерация, GDPR forget_user), гибридного векторного индекса и LivingEngine, а также точная граница с MemoryManager."
tags:
  - memory
  - knowledge-graph
  - fts5
  - embeddings
  - federation
  - privacy
verified:
  - by: openwiki/0.9.0
    at: 2026-12-04T08:26:56.603Z
sources:
  - id: openwiki-source-a75c95ae33635ca874d0c631
    resource: repo://slavik_bot/living_engine.py
  - id: openwiki-source-6737f2fd205ac68413a78e92
    resource: repo://slavik_bot/memory_engine/engine.py
  - id: openwiki-source-08c62c6ce44d88a1c1a9dac2
    resource: repo://slavik_bot/memory_engine/equations.py
  - id: openwiki-source-67d5741b09683050c50448c6
    resource: repo://slavik_bot/memory_engine/local_dense.py
  - id: openwiki-source-5663e8e12a27a81f1d3e77c6
    resource: repo://slavik_bot/memory_engine/schema.py
  - id: openwiki-source-3c63c6b5722604aabe07fb0d
    resource: repo://slavik_bot/memory.py
  - id: openwiki-source-33045b1ba319867c6ee57610
    resource: repo://slavik_bot/vector_memory.py
generated: { by: "antigravity", at: "2026-12-04T08:26:56.603Z" }
---

# Память 3.0, ассоциативный граф и гибридный поиск

> **Аналогия:** представь память Славика как два разных отдела в голове человека плюс архивный поиск. **System 1 (`recall_system1`)** — это быстрая интуиция за `<= 50 мс` без единого сетевого запроса: мгновенно подтягивает твёрдые факты, портреты собеседников, незакрытые обещания и стабильную «картину мира» чата. **System 2 (`consolidate_chat_system2`, `MemoryManager`)** — это спокойное осмысление в фоне: чистит дубли, строит связи в графе, «остужает» старые события, обновляет портреты и публикует кэш-стабильный снимок мира. А **Гибридный векторный поиск (`HybridVectorMemory`)** — это глубокий архивариус по всей истории сообщений, памяти и Медиа-сейфа, когда интуиции недостаточно.

---

## Поток данных и уровни памяти (L0 → L3)

```mermaid
flowchart TB
    MSG["Входящие сообщения и реакции Telegram (L0)"] --> DB[("messages + memory_source_state")]
    MSG --> MM["MemoryManager (memory.py — LLM-экстрактор и cadence)"]
    MSG --> LIV["LivingEngine (living_engine.py — повестка дня и реакции)"]
    MSG --> VEC["HybridVectorMemory (vector_memory.py — gemini-embedding-2 + FTS5)"]

    MM -->|"epoch + erasure fence check"| ME["MemoryEngine (memory_engine/engine.py — единый источник истины)"]
    LIV -->|"nudge_portrait"| ME
    TOOLS["Инструменты и Web Panel v2"] --> ME

    subgraph Storage["Каноническое хранилище Памяти 3.0"]
        ITEMS[("memory_items (L1 atomic, L2 situation, L3 portrait/culture, experience)")]
        EDGES[("memory_edges (граф Eq.2)")]
        FTS[("memory_fts_v3 (scope-indexed FTS5)")]
        SNAP[("memory_snapshots (кэш-стабильный мир)")]
        DENSE["LocalStaticDenseIndex (NumPy 256d в RAM)"]
    end

    ME --> ITEMS
    ME --> EDGES
    ME --> FTS
    ME --> SNAP
    ME --> DENSE
    ME -.->|"фоновая синк-задача"| VEC

    ITEMS --> S1["System 1: recall_system1() ≤ 50ms (RAM-кэш)"]
    EDGES --> S1
    FTS --> S1
    SNAP --> S1
    DENSE --> S1
    S1 --> PROMPT["Промпт хода (stable_world_block + dynamic block)"]
```

---

## Граница между новой `MemoryEngine` и `MemoryManager` (и судьба legacy-таблиц)

Частая путаница в кодовой базе — считать `memory.py` «старой параллельной базой памяти». Проверка исходного кода показывает чёткое разделение ролей:

| Компонент | Файл | Реальная роль в текущей архитектуре |
| :--- | :--- | :--- |
| **`MemoryEngine`** | `slavik_bot/memory_engine/engine.py` | **Единственный авторитетный слой хранения и чтения (Single Authority).** Владеет схемой `MEMORY3_DDL`, версионированием `memory_items`, индексами `memory_fts_v3`, графом `memory_edges`, федерацией, снапшотами, `recall_system1`, `consolidate_chat_system2` и `forget_user`. |
| **`MemoryManager`** | `slavik_bot/memory.py` | **Фоновый LLM-экстрактор и планировщик (не отдельное хранилище!).** Управляет защитой от параллельных гонок (`_compress_inflight`, `_dossier_inflight`, `_portrait_inflight`, `_reflect_inflight`) и счётчиками частоты сообщений (`bump_user_cadence`, шаг извлечения фактов — 20 сообщений). Все 6 фоновых LLM-вызовов обёрнуты в `telemetry_scope(chat_id=...)` и разделены на кэшируемый `system`-префикс (`_SYS_*`) + динамический `user`-блок. В `format_history_lines()` (`memory.py#L388-L415`) сохраняется авторская метка `Owner (с аккаунта Славика)` без подмены на `Owner`. Все структурированные записи отправляются исключительно в `MemoryEngine` с проверкой `memory_epochs` и `erasure_cutoff`. |
| **Legacy-таблицы (`LEGACY_MEMORY_TABLES`)** | `user_dossiers`, `dossier_facts`, `person_portraits`, `memory_palace`, `experience_journal` | Исторический слой старых версий (`schema.py:4-10`). `MemoryManager` в них **больше не пишет**; для окончательной зачистки предусмотрен метод `MemoryEngine.purge_legacy_and_reset_chatter_memory()`. |

---

## Математическое ядро Памяти 3.0 (`memory_engine/equations.py`)

Вместо хрупких эвристик «возьми топ-10 по косинусу» Память 3.0 опирается на 5 замкнутых формул:

| Формула | Название | Зачем нужна и как работает |
| :--- | :--- | :--- |
| **Eq. 1** | Конформный допуск и «честный ноль» (`conformal_p_value`, `admit_candidate`, `rrf_rank_key`, `assign_tier`) | Гарантирует, что на посторонний вопрос память вернёт **ноль мусора** одинаково при 10 и при 5 000 записях. Каждый кандидат проверяется по эмпирическому `p-value` относительно калибровочной выборки редких «нулевых» запросов (`_NULL_QUERY_SEED_PHRASES` в `memory_null_calibrations`, порог `alpha = 0.005`, верхняя граница ложного допуска `<= 2*alpha = 0.010`). Отклонённый канал даёт ровно 0 голосов в RRF (`k=20`). Прошедшие записи делятся на тиры **HOT / WARM / COLD**. |
| **Eq. 2** | Ограниченный 2-hop Max-Path Beam (`bounded_max_path_beam`) | Решает главную болезнь графов знаний — **«утечку через хабы»** (когда популярный участник со степенью 80 тянет в промпт десятки чужих фактов). Активация затухает как `A = 0.90 * A_prev * (1 / sqrt(d(u))) * w(u, v)`, где степень `d(u)` берётся по **всем** допустимым исходящим рёбрам *до* усечения до топ-8. Для узла со степенью `80` случайный лист получает `<= 0.0906 < 0.20` (ноль утечек). Пороги разделены: `>= 0.20` — только указатель (`pointer`), `>= 0.70` по цепочке проверенных рёбер — `fact_candidate`. |
| **Eq. 3** | Би-темпоральный нагрев и гистерезис (`compute_heat`, `effective_half_life`, `next_situation_stage`) | **Анти-бессмертие ситуаций:** `heat = 0.75 * 2^(-dt_obs/H) + 0.25 * 2^(-dt_use/H)`, где период полураспада ограничен сверху `H = min(H_max, H_0 * [1 + log2(1 + u)])` (для ситуаций `2..14` дней, для фактов профиля `90..365` дней). Гистерезис предотвращает дребезг статусов: `active -> cooling` при `< 0.55`, обратно `>= 0.70`; `cooling -> archived` при `< 0.20`, обратно `>= 0.35`. Нагрев `verified_use_count` растёт только от реального использования (`memory_verified_uses`), а не от показа в промпте. |
| **Eq. 4** | Решётка авторитета и Beta-алгебра (`AuthorityTier`, `beta_evidence_score`, `select_slot_winner`) | Атомарно разрешает противоречия по слоту (`slot_key`). Уровни авторитета: `0` (`INFERRED_OR_JOKE`) < `1` (`PEER_ASSERTION`) < `2` (`AUTH_SELF_ASSERTION`) < `3` (`EXPLICIT_SELF_CONFIRMATION`) < `4` (`ADMIN_POLICY`). Победитель выбирается лексикографически `(authority_tier, t_effective, o_source, log_odds, version_id)`: три шутки или чужих слуха **никогда** не перебьют личное подтверждение, а более свежее подтверждение атомарно вытесняет старое. |
| **Eq. 5** | Перекрытие для кросс-чат федерации (`compute_chat_overlap`) | Позволяет Славику помнить общих участников между родственными группами без утечек в чужие чаты. Требует двустороннего согласия, не работает для личных чатов (`chat_id >= 0`), проверяет `>= 3` общих активных людей, `>= 3` активных в каждом чате, `overlap >= 0.50` и `jaccard >= 0.15` (плюс исключение для крупных чатов-спутников: `>= 5` общих, `overlap >= 0.70`, `jaccard >= 0.05`). `isolated` или `blocked` с любой стороны накладывают жёсткое вето; федерация строго **1-hop** (контроль через `origin_chat_id`). |

---

## Как работает быстрый Recall (`System 1`) и консолдация (`System 2`)

### System 1: `recall_system1()` (цель `p95 ≤ 50 мс`, 0 сетевых вызовов) и RAM-кэширование
Работает по трём независимым каналам + опциональному графу:
1. **Канал 1 — Факты, ситуации, культура и уроки:** индексированный по скоупу поиск `memory_fts_v3` с весами BM25F (`aliases: 6.0, body: 3.0, cues: 1.0`, нормализация `ё → е` и лёгкий русский стемминг падежей) + опциональный локальный NumPy dense (`LocalStaticDenseIndex`) + фильтр Eq. 1. Технические уроки `family='experience'` про Python/matplotlib/DataFrame отфильтровываются на непрофильных бытовых запросах (`code_experience_off_topic`). Локальные факты чата всегда имеют приоритет при тай-брейке над федеративными.
2. **Канал 2 — Портреты и факты собеседников:** по отправителю, участникам в фокусе и совпадениям `entity_aliases` загружаются карточки из `portrait_details` + до 5 лучших фактов по каждому (локальный портрет строго побеждает федеративный).
3. **Канал 3 — Open Loops (незакрытые обещания/темы):** строго локальные (`scope_chat_id == cid`, до 4 штук).
4. **Опционально — Граф Eq. 2 (`ultra` или `enable_graph=True`):** расширяет топ-8 допущенных фактов по активным, не подавленным админом рёбрам `memory_edges`.
5. **RAM-кэш для SLA ≤ 50 мс на больших чатах (`1 300+` записей):**
   - `_load_eligible_items_map()` (`engine.py:2127-2197`) кэширует карту допустимых записей в `_eligible_cache` по `(chat_id, peers)` с инвалидацией по `_corpus_revs` и `_fence_rev`.
   - `_get_or_build_null_maxima()` (`engine.py:2031-2106`) для крупных корпусов (`≥ 60` записей) переиспользует калибровку Eq. 1 до 25 инкрементов ревизии / 10 минут (с немедленным сбросом на `forget_user`), убирая 30 синхронных FTS5-запросов после каждой фоновой записи.
6. **Активная субъектность агента (1-шаговое управление памятью):**
   - В `rendered_dynamic_block` каждая запись выводится с компактным якорем `[M-id vN]`, `[O-id vN]`, `[P-id vN]`, а список `System1Result.shown_refs` автоматически регистрируется в `TurnLedger.prompt_shown_refs`.
   - Это позволяет Славику за 1 шаг вызывать `memory_change` (`supersede`, `archive`, `resolve_loop`, `merge` + `merge_refs`, `pin`/`unpin`) и `remember(kind='portrait_note', target_user=...)` (модуль `slavik_bot/tool_domains/memory_agency.py`) без лишнего раунда `memory_open`, при этом `verified_use_count` по-прежнему не накручивается от одного показа в промпте.

### Антидубль на записи, System 2 и кэш-стабильность промпта
- **Предотвращение дублей в `upsert_memory_item()`:** для записей без `slot_key` (`atomic`, `situation`, `culture`, `experience`, `open_loop`) проверяется `_statements_near_duplicate()` (точное совпадение, общий 45-символьный префикс или token-Jaccard ≥ 0.72) — вместо клонирования 6 копий обновляются `salience`, `associative_cues` и `last_confirmed_at` существующей записи (`deduped=True`). Для массовой очистки уже накопленных копий доступен метод `deduplicate_active_items(chat_id=None)` (`engine.py:3633-3695`).
- **`consolidate_chat_system2(chat_id)` (zero-LLM):** деактивирует устаревшие рёбра на архивные/удалённые узлы, архивирует близкие дубликаты по всей базе чата (`_statements_near_duplicate`), синтезирует ассоциативные рёбра `shared_specific_entity` и `elaborates` (через `INSERT OR IGNORE`, уважая `suppressed_by_admin = 1`), затем пересчитывает Eq. 3 и обновляет снапшот.
- **`publish_world_snapshot(chat_id)`:** пересчитывает `heat` и стадии ситуаций, отбирает топ-8 ситуаций и **сортирует их детерминированно по `id`**, добавляет L3-культуру и активные уроки опыта (`experience`). **Важный инвариант:** изменчивые числа `heat` никогда не попадают в байты `world_text`, сохраняя KV-кэш OpenCode Go.
- **`resolve_sliding_window()`:** поддерживает «шагающее» скользящее окно диалога (`dialogue_window_size=50`, `stride=16`, бюджет `42 000` симв.) с сохранённым монотонным `anchor_msg_id` в `chat_window_state`.

---

## Два разных векторных/dense движка (не путать!)

В проекте осознанно существуют **две разные** системы векторного поиска под разные задачи:

| Движок | Файл и хранение | Модель и размерность | Где и зачем используется |
| :--- | :--- | :--- | :--- |
| **`LocalStaticDenseIndex`** | `slavik_bot/memory_engine/local_dense.py` (RAM-матрица `float32` на чат) | Встроенная детерминированная хеш-проекция русской морфологии + char 3/4-gram (`256d`, `blake2b`, ~0.3 мс) или опциональный `.npz` Model2Vec | Только внутри **System 1** (`ultra` или `enable_local_dense=True`), когда критична задержка `<= 50 мс` и полный отказ от сети. |
| **`HybridVectorMemory`** | `slavik_bot/vector_memory.py` (`vec_index` + FTS5 `vec_fts` в `slavik.db`) | Облачная **`opencode-go/gemini-embedding-2`** (`768d`, L2-нормализованные `float16` BLOB-ы) | Глубокий семантический поиск (`hybrid_search`): индексирует сырые сообщения (`msg`), канонические записи памяти (`memory_item`) и Медиа-сейф (`vault`). Комбинирует BM25 + косинус (скан до `15 000` векторов в `asyncio.to_thread`) через RRF (`k=60`, вес dense `1.25`) и калиброванный реранкинг `gemini-decision-1`. Строго фильтрует по `chat_id` (и `thread_id`) внутри SQL. |

---

## GDPR / Приватность (`forget_user`) и фоновая жизнь (`LivingEngine`)

### Каскад `MemoryEngine.forget_user()` (`memory_engine/engine.py:3129-3395`)
1. Атомарно инкрементирует монотонные эпохи `(global_epoch, chat_epoch)` в `memory_epochs` и записывает нестираемый барьер в `memory_erasure_fences` (защищает от возврата данных при бэкфилле или гонке с уже запущенным LLM-экстрактором).
2. Собирает алиасы и имена пользователя **до** их удаления, чтобы найти даже несвязанные (`subject_user_id=0`) упоминания в общих записях.
3. Затирает PII в личных записях, портретах и сниппетах `memory_evidence` (`status='erased'`), переводит общие L2/L3-записи с участием пользователя в `quarantined`, чистит `memory_fts_v3`, рёбра и `vec_index`.
4. Немедленно сбрасывает кэш dense-матрицы и перепубликует `memory_snapshots`.

### Фоновая жизнь (`slavik_bot/living_engine.py`)
- **Дневная повестка (`get_or_generate_daily_life`):** раз в день (по `UTC+5`) подтягивает 2–3 свежие новости через Tavily, проверяет последние 5 файлов `data/daily_life/*.json` (анти-повтор тем) и просит `aux_model` собрать реалистичный интеллектуальный фон дня **без выдуманных бытовых поломок** (жёсткий запрет в промпте). Неблокирующий `get_cached_daily_life()` безопасен для горячего пути и `/api/status`.
- **Реакции и удаления:** `classify_reaction()` раскладывает входящие эмодзи на `toxic / positive / funny / neutral` (для мягкого `nudge_portrait`), а `can_react_to_deletion()` держит 10-минутный кулдаун на подкол об удалённом сообщении.

---

## Связи с другими подсистемами и последствия изменений

| Связанная страница | Характер связи | Последствия изменений |
| :--- | :--- | :--- |
| [Жизненный цикл хода в Telegram](./telegram-turn-lifecycle.md) | На каждом ходе вызывает `resolve_sliding_window()`, `recall_system1()`, `get_cached_daily_life()` и запускает фоновые задачи `MemoryManager`. | Замедление `recall_system1()` напрямую увеличивает задержку каждого ответа Славика; изменение порядка строк в `world_text` ломает KV-кэш. |
| [База данных, схемы и состояние](../reference/database-and-state.md) | Описывает полную DDL-схему `slavik.db`, `vec_index` и блокировки `_write_lock` / `_vec_lock`. | `MemoryEngine` открывает собственное WAL-соединение `_own_conn`, но все записи сериализует через общий `db._write_lock` — нельзя вызывать вложенные методы с `_write_lock` (риск дедлока, см. комментарий в `set_federation_link`). |
| [Веб-панель и API](../reference/web-panel-and-api.md) | Панель v2 (`panel/routers/engine.py`, `graph.py`, `participants.py`, `recall.py`, `world.py`) управляет политиками, графом, федерацией и дебагом System 1. | Оптимистичная блокировка `VersionConflictError` (`expected_version`) маппится панелью в HTTP 409 Conflict. |
| [Техдолг, риски и дорожная карта](../governance/tech-debt-risks-and-roadmap.md) | Фиксирует монолитность `memory_engine/engine.py` (3 872 строки) и наличие неиспользуемых legacy-таблиц. | При дроблении `engine.py` нельзя нарушать инвариант «Single Authority» и сигнатуры, проверяемые AST-тестами. |
| [Глобальная архитектура и карта подсистем](../architecture/system-map.md) | Общее место Памяти 3.0 в процессе бота. | — |

---

## Подтверждённые факты, наблюдения и рекомендации

### Подтверждённые факты
- Политика по умолчанию (`_DEFAULT_POLICY` в `memory_engine/engine.py:46-71`) запускает чаты в режиме `mode = "pro"`, где `enable_graph = False` и `enable_local_dense = False`; граф Eq. 2 и локальный dense включаются в режиме `ultra` либо явным флагом политики.
- `HybridVectorMemory` использует `opencode-go/gemini-embedding-2` (768d float16) с пропуском повторного эмбеддинга неизменившихся записей (`skip_upsert`).
- Все фоновые записи `MemoryManager` защищены проверкой `memory_epochs`, чтобы `forget_user` не мог быть перезаписан параллельно выполнявшимся LLM-анализом.

### Наблюдения и техдолг
- `memory_engine/engine.py` (3 872 строки) объединяет сразу схему/политики, CRUD, федерацию, скользящее окно, System 1, System 2, `forget_user`, артефакты и бэкапы.
- При росте чата выше `MAX_VEC_CANDIDATES_SCAN = 15000` записей в `vec_index` плотный косинусный поиск в `HybridVectorMemory` сканирует только последние 15 000 записей (более старые остаются доступны через FTS5 и Telegram-поиск).

### Рекомендации
- Не менять модель эмбеддингов в `HybridVectorMemory` без полной очистки/переиндексации `vec_index`: векторы разных моделей несовместимы в одном пространстве.
- При отладке странных воспоминаний сначала проверять вкладку Recall Lab в Web Panel v2 (вызывает `recall_system1(dry_run=True)` с подробным `trace` причин допуска и отклонения по Eq. 1).
