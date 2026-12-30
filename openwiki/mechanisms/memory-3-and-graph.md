---
type: "Механизм"
title: "Память 3.0, граф, «Послевкусие» и визуальная память"
description: "Уровень 3: Cognitive Memory 3.0 (System 1/2, Eq.1–Eq.5, граф, федерация, GDPR forget_user), оптимизированный гибридный индекс Gemini Embedding 2 (гейт шума is_worth_msg_embedding, 30-сек микро-батчинг до 48, 1-часовой LRU-кэш запросов), «Послевкусие», единый family='self', визуальная память и LivingEngine на бесплатном поиске."
tags:
  - memory
  - knowledge-graph
  - fts5
  - embeddings
  - federation
  - privacy
  - dream
  - associations
verified:
  - by: openwiki/0.9.0
    at: 2026-12-30T14:48:55.888Z
sources:
  - id: openwiki-source-c4418c33efdff77b9b82a62d
    resource: repo://slavik_bot/connections.py
  - id: openwiki-source-1064d04439b23cf047f17fd5
    resource: repo://slavik_bot/emotion_engine.py
  - id: openwiki-source-83494e55345253327c7f048d
    resource: repo://slavik_bot/flight.py
  - id: openwiki-source-d7f4de37015be62d8e76a0fe
    resource: repo://slavik_bot/memory_engine/afterthought.py
  - id: openwiki-source-0da3b63a23357c5368cdd9cd
    resource: repo://slavik_bot/memory_engine/associations.py
  - id: openwiki-source-c8a5b1630779cbcb84e54774
    resource: repo://slavik_bot/memory_engine/dream.py
  - id: openwiki-source-6737f2fd205ac68413a78e92
    resource: repo://slavik_bot/memory_engine/engine.py
  - id: openwiki-source-08c62c6ce44d88a1c1a9dac2
    resource: repo://slavik_bot/memory_engine/equations.py
  - id: openwiki-source-b0f4d8584bf8306e6a57cbf7
    resource: repo://slavik_bot/memory_engine/evolution.py
  - id: openwiki-source-00df8ed2c7429bfaf2d03e90
    resource: repo://slavik_bot/memory_engine/maintenance.py
  - id: openwiki-source-ba74cd7d3caa2d696eb735db
    resource: repo://slavik_bot/memory_engine/relationships.py
  - id: openwiki-source-5663e8e12a27a81f1d3e77c6
    resource: repo://slavik_bot/memory_engine/schema.py
  - id: openwiki-source-95400467329b6672a78443a9
    resource: repo://slavik_bot/memory_engine/visual_memory.py
  - id: openwiki-source-3c63c6b5722604aabe07fb0d
    resource: repo://slavik_bot/memory.py
  - id: openwiki-source-10ab8a01eed4c504734ffa36
    resource: repo://slavik_bot/operation_registry.py
  - id: openwiki-source-720aef2e1b56d594ea969112
    resource: repo://slavik_bot/proactive_scheduler.py
  - id: openwiki-source-55f3fec8b3de84c3e8f9802c
    resource: repo://slavik_bot/project_store.py
  - id: openwiki-source-9f18f5d7b03eda47b7a18054
    resource: repo://slavik_bot/search_notebook.py
  - id: openwiki-source-33045b1ba319867c6ee57610
    resource: repo://slavik_bot/vector_memory.py
  - id: openwiki-source-542c033c61e265f6faa761ac
    resource: repo://tests/test_universal_investigation.py
  - id: openwiki-source-b585ceaaa495a00cfb569ca2
    resource: repo://tests/test_v390_wave4a_project_runtime_governor.py
generated: { by: "codex", at: "2026-12-30T14:48:55.888Z" }
---

# Память 3.0, ассоциативный граф и гибридный поиск

Состояние эмоций привязано к паре чат и автор. Принятый эпизод отношений даёт мягкий старт при расчёте симпатии или соперничества. Сценическое влечение хранится только в оперативной памяти и не переносится в другую тему.

Обычный запрос эмбеддинга получает до 450 мс, принудительный до 1,2 с. Чтение и ранжирование локальной матрицы выполняются отдельно. При наличии совпадений с оценкой от 0,38 в контекст попадают до четырёх дополнительных записей. Число показов не измеряет пользу. Сон учитывает сюжеты в ситуациях и лишь считает кандидатов на охлаждение без изменения их статуса.


> **Аналогия:** представь память Славика как два разных отдела в голове человека плюс архивный поиск. **System 1 (`recall_system1`)** — это извлечение контекста, которое с v34.3.5 может ждать сетевой эмбеддинг. Оно подтягивает твёрдые факты, портреты собеседников, незакрытые обещания и стабильную «картину мира» чата. **System 2 (`consolidate_chat_system2`, `MemoryManager`)** — это спокойное осмысление в фоне: чистит дубли, строит связи в графе, «остужает» старые события, обновляет портреты и публикует кэш-стабильный снимок мира. А **Гибридный векторный поиск (`HybridVectorMemory`)** — это глубокий архивариус по всей истории сообщений, памяти и Медиа-сейфа, когда интуиции недостаточно.

---

## Источники внешности и очистка снимков в v16

В карточках различаются персонажи, подписанные отдельно в одном кадре. Так общая сцена не становится доказательством совпадения персонажей. При удалении источника очищаются связанные снимки. При забывании пользователя очищается подробный контекст соответствующего чата, поскольку имя может встречаться и в чужих репликах. См. [визуальный контур](./visual-refs-art-and-safety.md).

## Поток данных и уровни памяти (L0 → L3)

```mermaid
flowchart TB
    MSG["Входящие сообщения и реакции Telegram (L0)"] --> DB[("messages")]
    DB -->|"свидетельство, правка или стирание"| SRC[("memory_source_state")]
    DB -->|"живая вставка автора"| CLOCK[("chat_people_directory")]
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
    ME -->|"общие записи без operational_skill"| SNAP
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
| **`MemoryManager`** | `slavik_bot/memory.py` | **Фоновый LLM-экстрактор и планировщик (не отдельное хранилище!).** Управляет защитой от параллельных гонок (`_compress_inflight`, `_dossier_inflight`, `_portrait_inflight`, `_reflect_inflight`) и счётчиками частоты сообщений (`bump_user_cadence`, шаг извлечения фактов — 20 сообщений). В `v13` компрессор больше не получает канон `self_*` и не перезаписывает мировоззрение Славика: `hall='self'` уходит строго в `family='experience', kind='self_candidate', status='shadow'`, авто-`open_loop` привязывается к реальному `subject_user_id`, эпизоды из экстрактора пишутся в `relationship_events` как `author='extractor', status='candidate'` (не загрязняют активную карточку до принятия Славиком/Послевкусием), а `system_quota_notice` в `format_history_lines()` помечается как системное сообщение кода. |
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

### System 1: `recall_system1()` (локальные каналы и семантическое дополнение) и RAM-кэширование
Работает по трём независимым каналам + опциональному графу:
1. **Канал 1 — Факты, ситуации, культура и уроки:** индексированный по скоупу поиск `memory_fts_v3` с весами BM25F (`aliases: 6.0, body: 3.0, cues: 1.0`, нормализация `ё → е` и лёгкий русский стемминг падежей) + локальный NumPy dense (`LocalStaticDenseIndex` в `local_dense.py`: **включён по умолчанию** в `_DEFAULT_POLICY` при `mode="pro"` и `ultra`, ускорен LRU-кэшем токен-векторов `_encode_token_vec_cached` до 8 192 токенов, быстрым `np.argpartition` top-k, векторизованной пакетной калибровкой `score_chat_batch_max()` через `mat @ Q_null.T` с кэшированием матрицы 180 зондов и фоновым прогревом на старте через `warm_active_chats()`) + фильтр Eq. 1. Технические уроки `family='experience'` про Python/matplotlib/DataFrame отфильтровываются на непрофильных бытовых запросах (`code_experience_off_topic`). Локальные факты чата всегда имеют приоритет при тай-брейке над федеративными.
2. **Канал 2 — Парный Recall (`v13 Pair-First`):** по отправителю, участникам в фокусе и совпадениям `entity_aliases` загружаются карточки из `portrait_details` (вкл. `stage`), до 5 лучших фактов, принятые эпизоды `relationship_events` (`status='accepted'` с приоритетом v13-авторства над замороженным `author='legacy'` архивом, с полными полями `ты:` / `реакция:` / `незакрыто:`) и привязанные личные визуальные закладки (`memory_media_links`, через быстрый индексный пречек `~0.05 мс`). Даже если у собеседника ещё нет формального портрета, но уже есть принятый совместный эпизод (например, из «Послевкусия»), синтезируется компактная карточка пары — Славик помнит живые моменты без утечек на посторонних.
3. **Канал 3 — Open Loops (`v13 pair-scoped`):** строго локальные (`scope_chat_id == cid`, до 4 штук, `open_loops_char_budget = 400`). Личные незакрытые ветки (`subject_user_id > 0`) выводятся для самого человека, при упоминании его имени или при явном совпадении темы запроса, не утекая на новичков.
4. **Граф Eq. 2 (`enable_graph=True` по умолчанию в `pro`/`ultra`, выключен в `lite`):** расширяет топ-8 допущенных фактов по активным, не подавленным админом рёбрам `memory_edges`.
5. **RAM-кэш и оптимизации `v11.2` для SLA ≤ 50 мс на больших чатах (`2 000+` записей на ARM64):**
   - `_load_eligible_bundle()` (`engine.py#L2323-L2436`) кэширует в `_eligible_cache` не только карту допустимых записей по `(chat_id, peers)`, но и прединдексированные словари `by_subject_idx` (портреты и факты участников) и `local_open_loop_ids`, исключая повторные проходы по тысячам словарей на каждом тёплом ходе; при пустой таблице `memory_erasure_fences` (`SELECT 1 ... LIMIT 1`) срабатывает fast-path без коррелированного подзапроса `NOT EXISTS` (при появлении хотя бы одного барьера фильтрация `forget_user` применяется строго).
   - `_compute_null_maxima("dense")` использует векторизованный `LocalStaticDenseIndex.score_chat_batch_max()` (`local_dense.py#L179-L206`, одно матричное умножение `mat @ Q_null.T` с кэшируемой матрицей зондов `_probe_mat_cache`), сокращая калибровку 180 нулевых зондов на ARM64 с `~350 мс` до нескольких миллисекунд.
   - `_get_or_build_null_maxima()` и `_ensure_local_dense_built()` (`engine.py#L2131-L2287`) применяют **stale-while-revalidate** для всех живых корпусов `≥ 10` записей (переиспользуют калибровку Eq. 1 и dense-матрицу до 25 инкрементов ревизии / 10 минут, обновляя в фоне без блокировки горячего хода).
   - На старте бота `SlavikUserbot.start()` включает `_prefer_bg_cold_dense = True` и запускает фоновый прогрев `warm_active_chats(limit=8)` (`engine.py#L2289-L2321`): даже если сообщение приходит до завершения прогрева, живой холодный ход не блокируется на `~1 с` ради сборки dense-матрицы, а переводит сборку dense + dense-калибровки в `_schedule_bg_dense_rebuild()` и отрабатывает по быстрому FTS5.
   - Все запросы чтения внутри `recall_system1()` (включая `memory_edges` и `memory_snapshots`, `engine.py#L2807-L2852`) направлены строго на `self.ro_conn`, исключая блокировки от фоновых записей System 2.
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
| **`HybridVectorMemory`** | `slavik_bot/vector_memory.py` (`vec_index` + FTS5 `vec_fts` в `slavik.db`) | Облачная **`opencode-go/gemini-embedding-2`** (`768d`, L2-нормализованные `float16` BLOB-ы) | Глубокий семантический поиск (`hybrid_search`): индексирует сырые сообщения (`msg`), канонические записи памяти (`memory_item`), Медиа-сейф (`vault`), стикеры и GIF. **Экономика API:** для сырых `msg` действует гейт `is_worth_msg_embedding(text)` (`≥ 28` значимых символов и `≥ 4` нешумовых слов — короткий шум индексируется локально в FTS5 за 0 вызовов API), одиночные записи сливаются через `enqueue_item()` в 30-секундные микро-батчи до `48` элементов, а кэш векторов запросов хранит до `1 024` нормализованных ключей в течение `3 600 с`. Комбинирует BM25 + косинус (скан до `15 000` векторов в `asyncio.to_thread`) через RRF и реранкинг `gemini-decision-1` / `scaledown/classify-1`. |

---

## Живая память персонажа `v13` (Personality 2.0): «Послевкусие», единый `family='self'` и визуально-стикерная память

Поверх базового движка Памяти 3.0 в `v13` объединены 6 взаимосвязанных контуров:

| Контур | Модуль / файлы | Что делает и как защищён |
| :--- | :--- | :--- |
| **1. Единая автобиография (`family='self'`)** | `memory_engine/evolution.py#L1-L740`, `memory_engine/dream.py#L786-L815`, `tool_domains/memory_agency.py` | Все добровольные сдвиги взглядов, вкусов, привычек, зацепок и заметок о сообществе (`view`, `habit`, `community_note`, `lesson`, `taste`, `pet_peeve`, `curiosity`) хранятся напрямую в `memory_items(family='self', slot_key='self:<topic>')` со стабильным головным ID (`E-<id> == M-<id>`), реальными `superseded`-версиями истории, `memory_evidence` и индексом `memory_fts_v3`. `dream.py` больше не дублирует `self_note_*` в таблицу `lore`, а на старте `migrate_self_evolution_to_memory_items()` и `migrate_self_notes_to_evolution()` идемпотентно сводят наследие в единый источник истины. |
| **2. «Послевкусие» и фоновые циклы** | `memory_engine/afterthought.py`, `proactive_scheduler.py` | В свободное время планировщик проверяет включение чата и `afterthought_enabled` для разбора реакций. У ежедневного сна свой флаг `dream_enabled`. |
| **3. Парные эпизоды отношений (`relationship_events`)** | `memory_engine/relationships.py#L1-L400`, `memory_engine/schema.py#L158-L180` | Расширена колонками `turn_id`, `bot_msg_ids_json`, `refs_json`, `author` (`slavik`/`slavik_afterthought`/`dream`/`code`/`extractor`/`legacy`) и `status` (`accepted`/`candidate`/`archived`). Замороженные до-v13 записи помечены `author='legacy'` и уступают место новым авторским эпизодам. Из `get_relationship_brief()` убраны механические директивы `_REL_STAGE_POSTURE` («подача:...») — только честные наблюдения (`[наблюдение]` / `[впечатление]`) и пометка давности `(давно, пересматриваемо)`. |
| **4. Добровольная визуальная и стикерная память (`v13`)** | `memory_engine/visual_memory.py#L1-L383`, `tool_domains/memory_agency.py`, `sticker_gif_engine.py`, `db.py#L2517-L2558` | Физические медиа остаются у технических владельцев (`stickers`, `saved_gifs`, `media_vault`, `art_generations`), а личный смысл Славика связывается через узкую таблицу `memory_media_links` (`remember(..., refs=['sticker:id', 'vault:id', 'art:mid', 'msg:mid'])`, `memory_change(..., refs=...)`, `recall(lane='visual')`, `memory_open`). **Приватный инвариант:** любые `msg:`/`vault:`/`art:` ссылки автоматически принуждают `scope_chat_id=chat_id` и `share_scope='local'`. **Retention-pin:** `db.rotate_chat_auto_gallery()` никогда не удаляет `auto_photo`/`auto_sticker`, на которые ссылается активная запись `memory_media_links`. **Любимые стикеры:** `list_favorite_sticker_doc_ids()` даёт органический буст (`+0.55`) в `search_stickers_hybrid()` строго в своём чате/глобале. **Долговечная связь доставок:** `sent_media_log` сохраняет `(chat_id, msg_id) -> media_source:media_key` на диск для всех стикеров, GIF, сейфа и артов, чтобы поздние реакции после рестарта точно обновляли `likes_count` и эпизоды. |
| **5. Ночной «Сон» (`dream.py`) и ассоциации (`associations.py`)** | `memory_engine/dream.py`, `memory_engine/associations.py` | Ночной сон (`dream_enabled=1`) верифицирует `experiential_shifts`, `discoveries` и `self_notes` напрямую в `memory_items(family='self')`. В `AssociationEngine` сканирование `relationship_events` переведено в режим **pair-first** (сначала до 15 принятых эпизодов именно с текущим `sender_id`, затем общие по чату) с 3-уровневым учётом использования (`cited` / `likely_used` / `lexical_only`) без ложного кулдауна на 1 общее слово. |
| **6. Каскад приватности `forget_user()` (`v13`)** | `memory_engine/maintenance.py#L120-L285` | При вызове `forget_me` дополнительно удаляются все `memory_media_links` на стёртые `memory_items`, сообщения (`msg:<cid>:<mid>`) и файлы сейфа (`vault:<vid>`) пользователя, чистится `sent_media_log` для его файлов сейфа, а в многопользовательских записях `art_generations` сам групповой арт сохраняется, но имя и упоминание удалившегося участника вычищаются из `participants_json` и `ref_notes`. |

---

## GDPR / Приватность (`forget_user`) и фоновая жизнь (`LivingEngine`)

### Видимость опыта и стирание в v39.0

Снимок мира включает только записи без персонального субъекта. Общий список уроков исключает персональный опыт. В поиске System 1, векторном дополнении и `memory_open` опыт с конкретным субъектом доступен только этому участнику. Записи `operational_skill` исключены из этих путей, включая соседей графа и историю версий. Проверка применяется к выборке текущего участника, общий кэш остаётся пригодным для следующего автора.

`_load_eligible_bundle` сравнивает ревизии корпуса и барьера до и после чтения. При смене барьера результат отбрасывается. После подтверждённого использования записи `record_verified_use` инвалидирует выборку. «Послевкусие» сверяет обе эпохи каждого участника после ответа модели. Рост локальной эпохи обнаруживается даже при большей глобальной.

1. Под блокировкой записи `forget_user` увеличивает эпоху, удаляет или помещает в карантин связанные записи, записывает барьер и фиксирует изменения. Кэши сбрасываются до освобождения блокировки. Квитанции и арты связываются с автором по его сообщениям и атрибуции доставки. У общих работ с участием автора можно убрать его атрибуцию с сохранением работы.
2. После освобождения блокировки реестр отменяет связанные задачи. Удаление файлов и очистка векторов проходят отдельно. Затем движок перепубликует снимки затронутых чатов.

Проверки в `tests/test_v390_wave1_sources_receipts_privacy.py` используют файловую SQLite, локальный вектор и имитацию ответа модели. [Схема источников и квитанций](../reference/database-and-state.md) описывает ключи связи с сообщением.

### Стирание данных проекта в 4A

При создании [проекта](./tools-sandbox-and-skills.md) хранилище фиксирует заказчика, известных субъектов и авторов исходных сообщений. Заметка добавляет автора и ссылку на версию сообщения. Перед отправкой проверяются обе эпохи каждого субъекта из сохранённой карты. Охват этой проверки определяется зарегистрированными идентификаторами.

Если стираемый участник входит в карту или сам заказал работу, `forget_user` отзывает аренду и удаляет [строку проекта и связанные квитанции](../reference/database-and-state.md) в транзакции стирания. После фиксации реестр отменяет задачу, менеджер закрывает сессию, затем удаляется каталог проекта. Интерактивные файлы чата остаются на месте. Сбой удаления каталога учитывается в `file_cleanup_errors`.

### Фоновая жизнь (`slavik_bot/living_engine.py`)
- **Дневная повестка (`get_or_generate_daily_life`):** раз в день (по `UTC+5`) подтягивает 2–3 свежие новости через бесплатный поиск без ключей (`free_web_search()` в `living_engine.py#L62-L95`), подмешивает послевкусие вчерашнего ночного сна (`last_dream_self_day` → `yesterday_echo`), проверяет последние файлы `data/daily_life/*.json` (анти-повтор тем) и просит `aux_model` собрать неформальный фон дня и темы. Неблокирующий `get_cached_daily_life()` безопасен для горячего пути и `/api/status`.
- **Реакции и удаления:** `classify_reaction()` раскладывает входящие эмодзи на `toxic / positive / funny / neutral` (для `nudge_portrait` и записи лёгких эпизодов в `relationship_events`), а `can_react_to_deletion()` держит 10-минутный кулдаун на подкол об удалённом сообщении.

### Контроль размера контекста (`dyn_ctx` и `context_enrichment.py`)
Чтобы не раздувать некэшируемый хвост промпта и сохранять высокий KV-cache hit ratio, наложены жёсткие бюджеты на динамические блоки (`persona.py`, `context_enrichment.py`): `enrichment_bundle` ужат до `1 600` символов (до 4 участников в фокусе, аватарки `≤ 90` симв.), `matched_lore`, `rolling_summary`, `daily_pulse`, `vault_items`, `matched_stickers`, `recent_actions` и `search_notebook` имеют верхние лимиты, `recent_bot_turns` дедуплицируется против видимых сообщений, а pre-turn подбор стикеров/GIF работает в режиме **lexical-first** (векторный запрос к `gemini-embedding-2` вызывается только на прямых обращениях при нехватке лексических совпадений).

---

## Зрительная память участников и героев

Таблица `visual_sightings` хранит наблюдения отдельно от ручных карточек `visual_entities`. Портрет привязан к аккаунту в конкретном чате по представлению автора на своём фото или в ответе на него. Поиск по внешности использует описания и ссылки на источники. Биометрических шаблонов нет. Наблюдения не передаются связанным чатам.

При удалении сообщения или изменении его текста, типа медиа или автора триггер убирает связанную запись. Забывание пользователя очищает привязки. Исторический прогон отсекает более поздние наблюдения. Подробнее см. [обработку изображений](visual-refs-art-and-safety.md).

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
- Политика по умолчанию (`_DEFAULT_POLICY` в `memory_engine/engine.py:48-73`) запускает чаты в режиме `mode = "pro"`, где `enable_graph = True`, `enable_local_dense = True` и `l3_portrait_char_budget = 2 200`; в режиме `lite` граф и локальный dense отключаются.
- `HybridVectorMemory` использует `opencode-go/gemini-embedding-2` (768d float16) с пропуском повторного эмбеддинга неизменившихся записей (`skip_upsert`).
- Все фоновые записи `MemoryManager` защищены проверкой `memory_epochs`, чтобы `forget_user` не мог быть перезаписан параллельно выполнявшимся LLM-анализом.

### Наблюдения и техдолг
- `memory_engine/engine.py` (`3 687` строк) уверенно удерживается ниже порога `4 000` строк за счёт выноса таймлайна отношений в `relationships.py`, сна в `dream.py`, обслуживания в `maintenance.py` и ассоциаций в `associations.py`.
- При росте чата выше `MAX_VEC_CANDIDATES_SCAN = 15000` записей в `vec_index` плотный косинусный поиск в `HybridVectorMemory` сканирует только последние 15 000 записей (более старые остаются доступны через FTS5 и Telegram-поиск).

### Рекомендации
- Не менять модель эмбеддингов в `HybridVectorMemory` без полной очистки/переиндексации `vec_index`: векторы разных моделей несовместимы в одном пространстве.
- При отладке странных воспоминаний сначала проверять вкладку Recall Lab в Web Panel v2 (вызывает `recall_system1(dry_run=True)` с подробным `trace` причин допуска и отклонения по Eq. 1).

### Связи внутри темы и охват исследования

`recall` с `lane=connections` принимает до шести фрагментов через вертикальную черту. Поиск охватывает локальные сообщения текущего чата и темы. В результатах видны крайние упоминания, общие авторы, ответы и совместные упоминания. Поле `sample` содержит примеры с идентификаторами, временем и цитатами. Счётчики действуют в пределах страницы из 5000 сообщений. Для продолжения надо передать `next_msg_id` как `msg_id`. Решение о связи событий принимает модель. Счётчик `literal_by_term` учитывает вхождения подстрок, `by_term` также включает близкие формы русских слов. В `similar_forms` видно, какое написание встретилось в источнике.

```mermaid
flowchart LR
    A[Текущая тема] --> B[Доступные сообщения]
    B --> C[Совпадения и ответы]
    C --> D[Выборка источников]
    C --> E[Курсор к ранней истории]
```

В истории исследований группы сохраняются параметры охвата, размер ответа инструмента и признаки сокращения выдержки и списка источников. Это помогает отличить предел выдачи от конца поиска. Доступ ограничен автором, темой, группой и сроком хранения.
