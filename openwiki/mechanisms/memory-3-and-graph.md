---
type: "Механизм"
title: "Память 3.0, граф, отношения, ассоциации и ночной сон"
description: "Уровень 3: Cognitive Memory 3.0 (System 1/2, Eq.1–Eq.5, граф, федерация, GDPR forget_user) и 5 фаз живой памяти персонажа: канон self_*/self_note_*, таймлайн отношений со стадиями и гистерезисом, ночной «Сон», бессознательные ассоциации с кулдауном и инициатива/обратная связь."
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
    at: 2026-12-07T10:36:22.628Z
sources:
  - id: openwiki-source-a75c95ae33635ca874d0c631
    resource: repo://slavik_bot/living_engine.py
  - id: openwiki-source-0da3b63a23357c5368cdd9cd
    resource: repo://slavik_bot/memory_engine/associations.py
  - id: openwiki-source-c8a5b1630779cbcb84e54774
    resource: repo://slavik_bot/memory_engine/dream.py
  - id: openwiki-source-6737f2fd205ac68413a78e92
    resource: repo://slavik_bot/memory_engine/engine.py
  - id: openwiki-source-08c62c6ce44d88a1c1a9dac2
    resource: repo://slavik_bot/memory_engine/equations.py
  - id: openwiki-source-67d5741b09683050c50448c6
    resource: repo://slavik_bot/memory_engine/local_dense.py
  - id: openwiki-source-ba74cd7d3caa2d696eb735db
    resource: repo://slavik_bot/memory_engine/relationships.py
  - id: openwiki-source-5663e8e12a27a81f1d3e77c6
    resource: repo://slavik_bot/memory_engine/schema.py
  - id: openwiki-source-3c63c6b5722604aabe07fb0d
    resource: repo://slavik_bot/memory.py
  - id: openwiki-source-720aef2e1b56d594ea969112
    resource: repo://slavik_bot/proactive_scheduler.py
  - id: openwiki-source-33045b1ba319867c6ee57610
    resource: repo://slavik_bot/vector_memory.py
generated: { by: "antigravity", at: "2026-12-07T10:36:22.628Z" }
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
1. **Канал 1 — Факты, ситуации, культура и уроки:** индексированный по скоупу поиск `memory_fts_v3` с весами BM25F (`aliases: 6.0, body: 3.0, cues: 1.0`, нормализация `ё → е` и лёгкий русский стемминг падежей) + локальный NumPy dense (`LocalStaticDenseIndex` в `local_dense.py`: **включён по умолчанию** в `_DEFAULT_POLICY` при `mode="pro"` и `ultra`, ускорен LRU-кэшем токен-векторов `_encode_token_vec_cached` до 8 192 токенов, быстрым `np.argpartition` top-k, векторизованной пакетной калибровкой `score_chat_batch_max()` через `mat @ Q_null.T` с кэшированием матрицы 180 зондов и фоновым прогревом на старте через `warm_active_chats()`) + фильтр Eq. 1. Технические уроки `family='experience'` про Python/matplotlib/DataFrame отфильтровываются на непрофильных бытовых запросах (`code_experience_off_topic`). Локальные факты чата всегда имеют приоритет при тай-брейке над федеративными.
2. **Канал 2 — Портреты, стадии и история отношений:** по отправителю, участникам в фокусе и совпадениям `entity_aliases` загружаются карточки из `portrait_details` + до 5 лучших фактов по каждому, а также батчем подтягиваются последние эпизоды из `relationship_events` и рассчитывается стадия отношений с гистерезисом (`compute_relationship_stage`). Бюджет `l3_portrait_char_budget = 2 200` символов (полный портрет + 2 эпизода на основного собеседника и компактные карточки на остальных 4–5 участников ветки), чтобы Славик видел контекст всех людей в диалоге. Локальный портрет строго побеждает федеративный.
3. **Канал 3 — Open Loops (незакрытые обещания/темы):** строго локальные (`scope_chat_id == cid`, до 4 штук, `open_loops_char_budget = 400`).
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
| **`HybridVectorMemory`** | `slavik_bot/vector_memory.py` (`vec_index` + FTS5 `vec_fts` в `slavik.db`) | Облачная **`opencode-go/gemini-embedding-2`** (`768d`, L2-нормализованные `float16` BLOB-ы) | Глубокий семантический поиск (`hybrid_search`): индексирует сырые сообщения (`msg`), канонические записи памяти (`memory_item`) и Медиа-сейф (`vault`). Комбинирует BM25 + косинус (скан до `15 000` векторов в `asyncio.to_thread`) через RRF (`k=60`, вес dense `1.25`) и калиброванный реранкинг `gemini-decision-1`. Строго фильтрует по `chat_id` (и `thread_id`) внутри SQL. |

---

## Пять фаз живой памяти персонажа (`v10.4`–`v11.0`)

Поверх базового движка Памяти 3.0 выстроены 5 модульных слоёв, превращающих Славика в живого участника со своей памятью, историей отношений и послевкусием вчерашнего дня:

| Фаза | Модуль / файлы | Что делает и как защищена |
| :--- | :--- | :--- |
| **Фаза 1: Канон и личная память (`self_*` / `self_note_*`)** | `persona.py`, `memory.py#L659-L735`, `db.py#L2020-L2115`, `tool_domains/memory_agency.py` | 16 записей `SELF_LORE` (плюс стабильное ядро `SLAVIK_SELF_CORE` в `stable_world_block` только для персоны `slavik`) и самообновляемые `self_note_*` исключительно из собственных сообщений Славика (`is_bot=1`) после `self_memory_since`. **Приватный скоупинг:** из ЛС, `private`/`dm`, `allow_nsfw=1`, изолированных чатов (`federation_mode='isolated'`) или не-`slavik` персон заметки пишутся в `scope=chat_{id}`, а в `global` — только из публичных SFW-групп. `bootstrap_defaults()` хранит per-item хеши и не затирает ручные правки Owner в панели. `memory_change(ref="self_note_...")` позволяет Славику править/удалять свои заметки (Ст. 9 Конституции). |
| **Фаза 2: Таймлайн отношений с опорами исхода (`v11.0–v11.1`)** | `memory_engine/relationships.py#L44-L290`, `memory_engine/schema.py#L158-L176`, `memory_engine/engine.py#L3561-L3585` | Таблица `relationship_events` хранит 5 опорных колонок (`slavik_action`, `human_reaction`, `unresolved_note`, `reaction_msg_id`, `evidence_kind`: `observation` vs `impression`). В `v11.1` добавлен точечный `get_relationship_event(chat_id, event_id)`, чтобы проактивный ход получал полный исходный эпизод и автора рядом с последующими сообщениями. `list_unresolved_relationship_notes()` / `resolve_relationship_unresolved_note()` связаны с `agenda_items.source_event_id`; `forget_user()` полностью затирает `relationship_events`. |
| **Фаза 3: Живой ночной «Сон» со сдвигами опыта (`v11.0`)** | `memory_engine/dream.py#L26-L290`, `#L320-L734`, `proactive_scheduler.py` | Запускается в idle-режиме раз в сутки **строго** для включённых чатов с `chats.dream_enabled == 1` и меткой `dream_done_{chat_id}`. В `v11.0` `_DREAM_SYS` и `verify_dream_output()` ищут реальные сдвиги опыта `experiential_shifts` (`opinion_shift` с обязательным `#msg_id` самого Славика, `closed_question`, `resolved_misunderstanding`, `shared_interest`) и фиксируют 3 опоры эпизода в `portrait_diffs`. Если за день реального сдвига не произошло, сон честно записывает `no_shift_today: true` без искусственного раздувания биографии. |
| **Фаза 4: Бессознательные ассоциации — 3-уровневый учёт (`v11.1`)** | `memory_engine/associations.py#L91-L380`, `#L381-L691`, `tg_client.py#L5104-L5120` | Zero-LLM слой (~2–15 мс, до 4 ассоциаций / 620 симв.): затухающий фокус внимания, `LocalStaticDenseIndex`, 2-хоповый граф `memory_edges`, `relationship_events`, вторичный `self_*` лор и локальный FTS5-подхват `toster_archive`. В `v11.1` `_classify_usage_match()` и `mark_used(..., delivered_text=..., opened_refs=...)` разделяют 3 уровня совпадения: **`cited`** (явная ссылка `M-id`/`#msg_id` или открыто `memory_open` + упоминание), **`likely_used`** (≥2 разных корня или цитируемая многословная фраза) и **`lexical_only`** (пересечение ровно 1 общего слова — например «комиксы»). На пер-чатовый кулдаун (6ч `self_*` / 8ч ассоциации) ставятся **только `cited` и `likely_used`** (`actually_used`) — одиночное общее слово никогда не прячет воспоминание! |
| **Фаза 5: Обратная связь и жизненный цикл обещаний (`v11.1`)** | `proactive_scheduler.py#L340-L680`, `db.py` (`source_event_id`/`source_loop_id`), `relationships.py` | Топ-3 заплюсованных реплик Славика подаются в `StyleCoach`. `evaluate_proactive_candidate()` и `run_proactive_sweep_once()` отбирают поводы по приоритету: (1) `promised_return` (`unresolved_note`), (2) `open_loop` (≥12ч), (3) `daily_spark`. В `v11.1` обещание **не закрывается в момент постановки в очередь**: связь хранится в `agenda_items.source_event_id` / `source_loop_id`, дубли блокируются через `has_active_agenda_for_source()`, а `unresolved_note` / `open_loop` закрываются в `deliver_due_agenda_item()` **только после подтверждённой доставки** (`sent_ids` / `sent_via_tools`) или осознанного `[SILENT]` модели — при сбое отправки обещание сохраняется! `_is_topic_already_exhausted()` учитывает отрицания и вопросы по подклаузам (фраза «Я ещё не разобрался с переводом» оставляет тему открытой). Строго при `allow_context_ai=1` И `allow_proactive=1`. |

---

## GDPR / Приватность (`forget_user`) и фоновая жизнь (`LivingEngine`)

### Каскад `MemoryEngine.forget_user()` (`memory_engine/engine.py#L3456-L3660`)
1. Атомарно инкрементирует монотонные эпохи `(global_epoch, chat_epoch)` в `memory_epochs` и записывает нестираемый барьер в `memory_erasure_fences` (защищает от возврата данных при бэкфилле или гонке с уже запущенным LLM-экстрактором).
2. Собирает алиасы и имена пользователя **до** их удаления, чтобы найти даже несвязанные (`subject_user_id=0`) упоминания в общих записях.
3. Затирает PII в личных записях, портретах и сниппетах `memory_evidence` (`status='erased'`), переводит общие L2/L3-записи с участием пользователя в `quarantined`, чистит `memory_fts_v3`, рёбра, **`relationship_events`** и `vec_index`.
4. Немедленно сбрасывает кэш dense-матрицы и перепубликует `memory_snapshots`.

### Фоновая жизнь (`slavik_bot/living_engine.py`)
- **Дневная повестка (`get_or_generate_daily_life`):** раз в день (по `UTC+5`) подтягивает 2–3 живые новости по интересам Славика (инди-игры/драмы, ИИ-релизы/мемы, культовое кино/аниме, интернет-абсурд) через Tavily, подмешивает послевкусие вчерашнего ночного сна (`last_dream_self_day` → `yesterday_echo`), проверяет последние 5 файлов `data/daily_life/*.json` (анти-повтор тем) и просит `aux_model` собрать неформальный фон дня, темы и творческий зуд (`creative_itch`) **без академического официоза и без выдуманных бытовых поломок**. Неблокирующий `get_cached_daily_life()` безопасен для горячего пути и `/api/status`.
- **Реакции и удаления:** `classify_reaction()` раскладывает входящие эмодзи на `toxic / positive / funny / neutral` (для `nudge_portrait` и записи лёгких эпизодов в `relationship_events`), а `can_react_to_deletion()` держит 10-минутный кулдаун на подкол об удалённом сообщении.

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
- Политика по умолчанию (`_DEFAULT_POLICY` в `memory_engine/engine.py:48-73`) запускает чаты в режиме `mode = "pro"`, где `enable_graph = True`, `enable_local_dense = True` и `l3_portrait_char_budget = 2 200`; в режиме `lite` граф и локальный dense отключаются.
- `HybridVectorMemory` использует `opencode-go/gemini-embedding-2` (768d float16) с пропуском повторного эмбеддинга неизменившихся записей (`skip_upsert`).
- Все фоновые записи `MemoryManager` защищены проверкой `memory_epochs`, чтобы `forget_user` не мог быть перезаписан параллельно выполнявшимся LLM-анализом.

### Наблюдения и техдолг
- `memory_engine/engine.py` (`3 687` строк) уверенно удерживается ниже порога `4 000` строк за счёт выноса таймлайна отношений в `relationships.py`, сна в `dream.py`, обслуживания в `maintenance.py` и ассоциаций в `associations.py`.
- При росте чата выше `MAX_VEC_CANDIDATES_SCAN = 15000` записей в `vec_index` плотный косинусный поиск в `HybridVectorMemory` сканирует только последние 15 000 записей (более старые остаются доступны через FTS5 и Telegram-поиск).

### Рекомендации
- Не менять модель эмбеддингов в `HybridVectorMemory` без полной очистки/переиндексации `vec_index`: векторы разных моделей несовместимы в одном пространстве.
- При отладке странных воспоминаний сначала проверять вкладку Recall Lab в Web Panel v2 (вызывает `recall_system1(dry_run=True)` с подробным `trace` причин допуска и отклонения по Eq. 1).
