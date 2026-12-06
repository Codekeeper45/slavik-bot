---
type: "Механизм"
title: "Жизненный цикл хода в Telegram"
description: "Уровень 3: сквозной путь сообщения в Slavik Bot v10.7 — наблюдение ассоциаций, триггеры Decision-1, последовательный пайплайн System 1 + Associations → StyleCoach, допуск выразительных тулов в _context_ai_check_missing, тул-луп, пост-доставка mark_used, ночной сон по dream_enabled и полноценный агентный выход _run_proactive_agenda_turn в _agenda_ticker."
tags:
  - telegram
  - turn-lifecycle
  - speed-engine
  - prompt-cache
  - tool-loop
  - anti-ban
  - harness
verified:
  - by: openwiki/0.9.0
    at: 2026-12-06T18:56:04.367Z
sources:
  - id: openwiki-source-741bfac34f4a47f4116717f8
    resource: repo://slavik_bot/burst_sender.py
  - id: openwiki-source-095018c3bda77bd4f0025530
    resource: repo://slavik_bot/clocktower/tg_bridge.py
  - id: openwiki-source-45f8a4fb61c9aa93dc5b7d83
    resource: repo://slavik_bot/commands.py
  - id: openwiki-source-1e363b4b117e01c310d34333
    resource: repo://slavik_bot/harness.py
  - id: openwiki-source-a75c95ae33635ca874d0c631
    resource: repo://slavik_bot/living_engine.py
  - id: openwiki-source-0b68bf9afe47fbec950a92df
    resource: repo://slavik_bot/llm.py
  - id: openwiki-source-0cb03aa83b4f01cab24bb409
    resource: repo://slavik_bot/prompt_assembler.py
  - id: openwiki-source-aff942a1f1a815aa6626d740
    resource: repo://slavik_bot/style_coach.py
  - id: openwiki-source-6073f7d77755812a5dc07983
    resource: repo://slavik_bot/tg_client.py
  - id: openwiki-source-8a5a386f99608b5444bca4d8
    resource: repo://slavik_bot/typos.py
  - id: openwiki-source-3e993daaf7d98d86822a2391
    resource: repo://tests/test_v78_perf_and_timeouts.py
generated: { by: "antigravity", at: "2026-12-06T18:56:04.367Z" }
---

# Жизненный цикл хода в Telegram, контекст и антибан-доставка

> **Аналогия:** живой разговор за большим столом на гоночном пит-стопе: чтение памяти идёт по lock-free RO каналу, лёгкие реплики не тратят лишнее время на глубокое «размышление», песочница уже прогрета в фоне, сон памяти ждёт паузы в чатах, а печать ответа не делает лишний сон «печатает...», если бот уже думал дольше 0.8с. При этом в `v10.3` закрыты все обходы игнор-листа, налажено различение ручных сообщений Owner с аккаунта бота и добавлены нативные Telegram-упоминания людей без `@username`.

---

## Сквозная диаграмма одного хода (`v10.3`)

```mermaid
sequenceDiagram
    autonumber
    participant TG as Telegram MTProto (Telethon)
    participant BOT as SlavikUserbot (tg_client.py)
    participant Q as QuotaManager (quotas.py)
    participant MEM as MemoryEngine (RO WAL System 1)
    participant ASM as PromptAssembler
    participant LLM as LLMClient (Adaptive Effort + KV-Cache)
    participant TOOL as ToolExecutor + WarmPool
    participant SEND as AntiBanSender (HTML + tg://user?id=)
    participant OBS as 6-Phase Waterfall + Diagnostics

    TG->>BOT: Входящее сообщение / альбом / удаление
    BOT->>BOT: Игнор-лист (ЛС, группы, команды, реплаи) → SQLite + ContextEnrichment → _classify_trigger()
    BOT->>Q: _user_inflight + check_and_consume('msg')
    BOT->>BOT: _chat_lock(chat_id) + telemetry_scope(turn_id) [pre_turn_db_ms]
    BOT->>MEM: resolve_sliding_window() + lock-free RO recall_system1() [recall_ms]
    BOT->>ASM: assemble_chat_messages(static_sys, stable_world, history, dyn_ctx)
    loop До MAX_TOOL_STEPS=50 / MAX_TURN_WALL_SEC=600s (лимиты не сжимаются!)
        BOT->>LLM: chat_complete(effort=choose_adaptive_reasoning_effort, prompt_cache_key) [llm_ms]
        opt Есть tool_calls
            BOT->>TOOL: ro_sem=Semaphore(6) parallel / mutating seq + WarmPool O(1) swap [tools_ms, sandbox_boot_ms]
        end
    end
    BOT->>BOT: Grounding retry + [SILENT] (read-only vs mutating) + 4-слойная валидация #msg_id + text_integrity
    BOT->>SEND: send_burst(..., already_typed_ms=gen_ms, HTML + tg://user?id=) [sender_pacing_ms]
    BOT->>OBS: evaluate_turn_anomalies() + save_turn_trace(phases_json)
    Note over BOT: _idle_sleep_scheduler() запускает Daily Sleep Cycle только при 0 активных ходов ≥90с
```

---

## Speed Engine и ключевые механизмы жизненного цикла (`v10.3`)

1. **Dedicated Read-Only WAL SQLite Pool (`db.py`, `memory_engine/engine.py`):** `Database._ro_conn` и `MemoryEngine._own_ro_conn` снимают блокировку System 1 recall от фоновых записей (`p95 < 10мс` в тестах).
2. **Адаптивный `reasoning_effort` и KV-Cache Affinity (`llm.py#L108-L165`, `#L935-L968`):** `choose_adaptive_reasoning_effort()` при `reasoning_effort="auto"` направляет короткие разговорные реплики на `none`/`low`, а сложные и кодовые шаги — на `medium`; для CliProxy передаётся `prompt_cache_key` с безопасным 400-retry.
3. **Предпрогрев `SandboxWarmPool` (`tg_client.py#L465-L475`), Idle-Gated Sleep Cycle и ночной «Сон» (`tg_client.py#L587-L660`):** при авторизации запускается standby-контейнер песочницы, а планировщик `_idle_sleep_scheduler` (только когда 0 активных ходов ≥90с) выполняет системную консолидацию памяти и затем запускает `run_chat_dream()` (`memory_engine/dream.py`) **строго** для включённых чатов с `chats.dream_enabled == 1` (не чаще 1 раза в сутки).
4. **Контекстное обогащение (`context_enrichment.py#L326-L420`) и on-demand STT:** `ContextEnrichmentEngine` подгружает контекст веток и реплаев, а если участник ответил на нерасшифрованное голосовое или видео-кружок (`video_note`), бот делает on-demand STT с очисткой старых метаданных без двойных префиксов (до 700 симв.).
5. **Метка ручных сообщений владельца (`tg_client.py#L1254-L1285`, `prompt_assembler.py#L133`):** сообщения, отправленные вручную Owner с аккаунта Славика, помечаются как `Owner (с аккаунта Славика)` и сохраняют эту метку во всех форматтерах (`PromptAssembler`, `memory.py`, `style_coach.py`) без затирания в обычный `Owner`.
6. **Последовательный контекстный пайплайн, Zero-Wait Overlap Typing, 6-фазная телеметрия и фазы живой памяти (`v10.7`):**
   - Каждое входящее текстовое сообщение обновляет затухающий фокус внимания `self.associations.observe_message()` (zero LLM).
   - На этапе пре-хода **Stage 1 (~10–25 мс локально)** сначала выполняются `recall_system1()` (с `enable_graph=True`, `enable_local_dense=True`, бюджетом портретов `2 200` симв.) и `self.associations.surface_associations()` (семантический dense + 2-хоповый граф + `relationship_events` + вторичный `self_*` + опциональный локальный FTS5-подхват `toster_archive` в чатах шоу), а для персоны `slavik` байт-стабильный `SLAVIK_SELF_CORE` кладётся в префикс-кэшируемый `stable_world_block`.
   - **Stage 2 (`tg_client.py#L4280-L4365`):** только после этого вызывается `StyleCoach` (с транспортным таймаутом `12s`, пропуская тривиальные 1–2-словные пинги и буквальные эхо-команды через `should_skip_style_coach_trivial()`), получая в `build_style_coach_context()` уже найденные воспоминания (`recalled_memory`), всплывшие ассоциации (`associations_text`), подборку стикеров (`matched_stickers`), локальные мемы, `relationship_brief`, топ «золотых» реплик и разрешённые спонтанные ходы (`capabilities_hint`).
   - При запуске бота `warm_startup_caches_for_bot` (`clocktower/tg_bridge.py`) в фоне прогревает пины, админов и локальные dense-матрицы `MemoryEngine`, устраняя холодный старт на первом ходе. В `living_engine.py` расширен позитивный словарь реакций (`👍`, `❤‍🔥`, `❤️‍🔥` → `positive`; `😭` → `funny`).
   - В протоколе вклинивания `_context_ai_check_missing()` (`tg_client.py#L1464-L1486`) выразительные и творческие тулы (`CONTEXT_EXPRESSIVE_TOOLS`: `send_sticker`, `media_vault`, `send_web_image`, `generate_art`, `send_voice`, `python_repl`, `telegram_poll`, `chat_game`) и `toster_archive` проходят сразу без штрафного ретрая, сохраняя при этом защиту от голословных фактов.
   - Кулдаун ассоциаций и использованного `self_*` лора (`self.associations.mark_used()`, `tg_client.py#L5454`) ставится **только после реальной доставки ответа** (не на `[SILENT]`).
   - В `_agenda_ticker()` (`tg_client.py#L2982-L3155`) при первом запуске выполняется идемпотентный бэкфилл `relationship_events` (`rel_events_backfilled_v1`), а все напоминания и дневная инициатива (`open_loop` либо живая тема/`creative_itch` из `LivingEngine`, строго в чатах `allow_context_ai=1` И `allow_proactive=1`, не чаще 1 раза/день и без вмешательства в `spontaneous`) исполняются через полноценный агентный ход `_run_proactive_agenda_turn()` (`tg_client.py#L2819-L2980`) с полной персоной, историей чата, памятью и разрешёнными инструментами.
   - `AntiBanSender` пропускает искусственный сон «печатает...», если генерация уже шла ≥800мс, а `turn_traces.phases_json` фиксирует все 6 фаз тайминга.

---

## Этапы жизненного цикла и инварианты `v10.3`

1. **Приём, игнор-лист и триггеры (`tg_client.py#L1945-L2120`, `commands.py#L890-L950`):**
   - Проверка `is_user_ignored` выполняется **выше** `if is_dm:` в `_classify_trigger`, а также блокирует команды в `commands.try_handle`, корреляцию follow-up, триггеры удаления, некэшированный `reply_to_message` и вырезает инлайн `[reply #id]`/`[quote #id: ...]` на сообщения из ЧС (владелец никогда не блокируется).
   - Классификация: `direct` (ЛС, временный игровой пропуск `game_dm` для участников активных групповых игр при `dm.enabled = 0`, активные догадки/безумие/Растяпа в чат-играх через `classify_group_game_trigger`, реплай, `@mention`, алиас), `spontaneous` (случайный шанс с отсевом коротких 1–2-словных междометий `< 14` симв. и `< 3` слов) или `context_ai` (Decision-1). До вызова LLM `try_send_fast_game_reply()` обрабатывает механические игровые вводы (`+`/`-` в лобби, текстовые голоса, `/мояроль`, `/шепот`, лаконичные ночные выборы), а `sync_poll_vote_to_games()` синхронизирует открытые Telegram-опросы в реальном времени.
2. **Квоты, скрытый `StyleCoach` и `PromptAssembler` (`prompt_assembler.py#L80-L394`):**
   - `assemble_chat_messages()` держит байт-стабильный `static_sys` + `stable_world_block` + шагающее окно диалога в начале и выносит всё изменчивое в финальный пользовательский хвост (`dyn_ctx`) с явным разделением спикеров и свободой живой формы (от стикера/мема до байки, анекдота, острой/чёрной шутки или спонтанного тула).
   - Инструмент `style_consult` автоматически скрывается из `turn_tools`, когда глобальная настройка `style_coach_enabled` выключена.
3. **Агентный цикл и Runtime Harness (`tg_client.py#L4045-L4400`, `harness.py`):**
   - Бюджеты неприкосновенны: **`MAX_TOOL_STEPS = 50`**, **`MAX_TURN_WALL_SEC = 600.0`**, `ro_sem = asyncio.Semaphore(6)` (read-only параллельно, мутирующие последовательно), таймаут `420.0` для `python_repl` и `150.0` для остальных.
   - `TurnLedger`, `BeforeToolRegistry`, неразрушающее сжатие `res#N` и grounding retry (`_detect_ungrounded_claim`).
4. **Пост-обработка, `[SILENT]`, целостность текста, `#msg_id` и нативный HTML (`tg_client.py#L4612-L4860`, `burst_sender.py#L415-L545`):**
   - `[SILENT]` opt-out (`_is_silent_opt_out`, `_silent_twice`) проверяет `ToolExecutor.is_read_only_call` по записям `TurnLedger`: не подавляет отчёт после мутирующих тулов, корректно исполняет инлайн-реакции `[react:]` из `res_fix` и пропускает фоновую рефлексию `maybe_reflect_episode` при двойном `[SILENT]`.
   - `_text_integrity_issue()` (`tg_client.py#L1322-L1375`) отлавливает CJK/не-русскую кириллическую порчу токенов, но допускает осознанный перевод/ответ на казахском, японском, китайском или корейском, когда об этом просил собеседник.
   - 4-слойная проверка `#msg_id` (`extract_candidate_msg_ids`): несуществующие/удалённые ID вычищаются из БД и рендерятся обычным текстом.
   - **Нативные упоминания `tg://user?id=` (`burst_sender.py#L415-L530`):** `[Имя](tg://user?id=123456)` преобразуется в `<a href="tg://user?id=123456">Имя</a>` и **сохраняется даже в строгих чатах с `allow_tg_links=False`** (Telethon компилирует их в `InputMessageEntityMentionName`, а не URL), тогда как `t.me`/`tg://join` ссылки по-прежнему вырезаются. В `send_album_safe()` (`burst_sender.py#L1087`) подписи усекаются до 1024 символов уже после HTML-экранирования.

> [!WARNING]
> В `tests/test_v78_perf_and_timeouts.py` проверяется буквальный исходный код `SlavikUserbot._generate_and_send_reply` (`ro_sem = asyncio.Semaphore(6)`, `base_to = 420.0 if item["fn"] == "python_repl" else 150.0`, отсутствие `_match_skill_hint`), а `tests/test_audit_fixes.py::test_h1_static_ast_signatures` валидирует все `self.*` и 20 кросс-модульных атрибутов.

---

## Связанные страницы
- [Чат-игры, ведущий и движок «Башня» (Секты и Фиалки)](./chat-games-and-clocktower.md)
- [Агентные инструменты (52), батчинг, StreamMoments и песочница](./tools-sandbox-and-skills.md)
- [LLM-шлюз, Decision-1, Vision, StyleCoach и голосовой контур](./llm-models-and-voice.md)
- [Квоты, тарифные планы, управление активностью и защита от флуда](./quotas-and-antiabuse.md)
- [Наблюдаемость, 6-фазный Waterfall, Экзамен 20/20, Shadow Bench (229) и ИИ-Оценщик](./observability-exams-and-ai-reviewer.md)
- [Технический долг, архитектурные риски и дорожная карта](../governance/tech-debt-risks-and-roadmap.md)
