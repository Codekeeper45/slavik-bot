---
type: "Механизм"
title: "Жизненный цикл хода Telegram и Speed Engine v9.6"
description: "Сквозной путь сообщения в Slavik Bot v9.6: триггеры, lock-free RO WAL System 1, PromptAssembler, адаптивный reasoning_effort + KV-cache affinity, тул-луп без урезания бюджетов, zero-wait overlap typing, idle-gated Sleep Cycle и 6-фазная телеметрия хода."
tags: [telegram, turn-lifecycle, speed-engine, prompt-cache, tool-loop, anti-ban, harness, v9-6]
verified:
  - by: openwiki/0.9.0
    at: 2026-12-03T18:57:47.960Z
sources:
  - id: openwiki-source-741bfac34f4a47f4116717f8
    resource: repo://slavik_bot/burst_sender.py
  - id: openwiki-source-45f8a4fb61c9aa93dc5b7d83
    resource: repo://slavik_bot/commands.py
  - id: openwiki-source-1e363b4b117e01c310d34333
    resource: repo://slavik_bot/harness.py
  - id: openwiki-source-0b68bf9afe47fbec950a92df
    resource: repo://slavik_bot/llm.py
  - id: openwiki-source-0cb03aa83b4f01cab24bb409
    resource: repo://slavik_bot/prompt_assembler.py
  - id: openwiki-source-6073f7d77755812a5dc07983
    resource: repo://slavik_bot/tg_client.py
  - id: openwiki-source-8a5a386f99608b5444bca4d8
    resource: repo://slavik_bot/typos.py
  - id: openwiki-source-3e993daaf7d98d86822a2391
    resource: repo://tests/test_v78_perf_and_timeouts.py
generated: { by: "antigravity", at: "2026-12-03T18:57:47.960Z" }
---

# Жизненный цикл хода Telegram и Speed Engine v9.6

> **Аналогия:** живой разговор за большим столом, который в **v9.6** перевели на гоночный пит-стоп без потери качества: чтение памяти идёт по отдельному lock-free каналу (не ждёт записей), лёгкие реплики не тратят лишнее время на глубокое «размышление», контейнер песочницы уже прогрет в фоне, сон памяти ждёт паузы в чатах, а печать ответа не делает повторную задержку «печатает...», если бот уже думал дольше 0.8с.

---

## Сквозная диаграмма одного хода (`v9.6 Speed Engine`)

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
    participant SEND as AntiBanSender (Per-Chat Lock + Overlap Typing)
    participant OBS as 6-Phase Waterfall + Diagnostics

    TG->>BOT: Входящее сообщение / альбом
    BOT->>BOT: Игнор-лист → SQLite + vec_index → _classify_trigger()
    BOT->>Q: _user_inflight + check_and_consume('msg')
    BOT->>BOT: _chat_lock(chat_id) + telemetry_scope(turn_id) [pre_turn_db_ms]
    BOT->>MEM: resolve_sliding_window() + lock-free RO recall_system1() [recall_ms]
    BOT->>ASM: assemble_chat_messages(static_sys, stable_world, history, volatile_tail)
    loop До MAX_TOOL_STEPS=50 / MAX_TURN_WALL_SEC=600s (лимиты не сжимаются!)
        BOT->>LLM: chat_complete(effort=choose_adaptive_reasoning_effort, prompt_cache_key) [llm_ms]
        opt Есть tool_calls
            BOT->>TOOL: ro_sem=Semaphore(6) parallel / mutating seq + WarmPool O(1) swap [tools_ms, sandbox_boot_ms]
        end
    end
    BOT->>BOT: Grounding retry + [SILENT] + 4-слойная валидация #msg_id
    BOT->>SEND: send_burst(..., already_typed_ms=gen_ms) [sender_pacing_ms]
    BOT->>OBS: evaluate_turn_anomalies() + save_turn_trace(phases_json)
    Note over BOT: _idle_sleep_scheduler() запускает Daily Sleep Cycle только при 0 активных ходов ≥90с
```

---

## Speed Engine v9.6: 6 механизмов ускорения без сжатия лимитов ИИ

1. **Dedicated Read-Only WAL SQLite Pool (`db.py`, `memory_engine/engine.py`):** `Database._ro_conn` (`?mode=ro`, `PRAGMA query_only=ON`) и `MemoryEngine._own_ro_conn` снимают блокировку System 1 recall от фоновых записей (под конкурентной записью `recall_system1` укладывается в `p95 < 10мс` в тестах). Дополнительно включён stale-while-revalidate refresh для null-maxima и ранжирование фактов спикера по релевантности к запросу.
2. **Адаптивный `reasoning_effort` и KV-Cache Affinity (`llm.py:68-120, 880-915`):**
   - При настройке `reasoning_effort="auto"` функция `choose_adaptive_reasoning_effort()` направляет короткие разговорные реплики без инструментов на `none`/`low` (живые прод-ходы `2.3–4.9с`), а сложные, кодовые и многошаговые раунды — на `medium` (явные ручные overrides уважаются).
   - Для OpenAI-совместимых CliProxy-моделей (`gpt-6.1-terra` и др.) добавлены `prompt_cache_key`, `user` и `x-session-id` с безопасным 400-retry, который автоматически снимает неподдерживаемые поля.
   - Decision-1 при HTTP 429 на OpenCode Go автоматически падает на быстрый CliProxy (`gpt-6-luna` / `gpt-6.1-terra`, `reasoning_effort="none"`).
3. **Предпрогрев `SandboxWarmPool` при старте (`tg_client.py:389`):** сразу в `_on_authorized()` стартует `self.sandbox.start_warm_pool(1)`, держащий 1 готовый standby-контейнер Docker с фоновым пре-импортом `numpy/pandas/matplotlib/PIL`.
4. **Idle-Gated Daily Sleep Cycle (`tg_client.py:437-475`):** тяжёлый ночной цикл консолидации памяти вынесен из горячего пути `_generate_and_send_reply` в фоновый `_idle_sleep_scheduler()`, который запускается строго когда `0` активных ходов длится `>= 90с` (и полностью отключён в Shadow Bench).
5. **Zero-Wait Overlap Typing и Per-Chat Lock (`burst_sender.py:667-686, 812-905`):** `AntiBanSender` переведён на per-chat сериализацию `_chat_lock(chat_id)` (при лёгком глобальном лимитере `14 сообщ./мин` и `1.5с` межчатового зазора) и принимает `already_typed_ms`: если генерация уже шла `>= 800мс`, искусственный сон «печатает...» на первом пузыре пропускается.
6. **6-фазная инструментация хода (`phases_json`):** на каждом ходе замеряются и сохраняются в `turn_traces.phases_json` 6 фаз: `pre_turn_db_ms`, `recall_ms`, `llm_ms`, `tools_ms`, `sandbox_boot_ms`, `sender_pacing_ms` и итоговый `effort`.

---

## Этапы жизненного цикла (инварианты и контракты)

1. **Приём и триггеры (`tg_client.py`, `commands.py`):** фильтр `ignored_users` (кроме Owner), индексация текста/медиа в SQLite + `HybridVectorMemory`, перехват `/сл...` в `CommandHandler`, классификация `direct` / `spontaneous` / `context_ai` (Decision-1).
2. **Квоты и сборка кэш-стабильного промпта (`quotas.py`, `prompt_assembler.py`):** `_user_inflight` → `QuotaManager` → `_chat_lock(chat_id)` → `assemble_chat_messages()` держит байт-стабильный `static_sys` + `stable_world_block` + шагающее окно `50..66` (`stride=16`) в начале и выносит всё изменчивое в `volatile_tail`.
3. **Агентный цикл и Runtime Harness (`tg_client.py:3100-3460`, `harness.py`):**
   - Бюджеты неприкосновенны: **`MAX_TOOL_STEPS = 50`**, **`MAX_TURN_WALL_SEC = 600.0`**, `ro_sem = asyncio.Semaphore(6)` (read-only параллельно, мутирующие последовательно), внешний таймаут `base_to = 420.0 if item["fn"] == "python_repl" else 150.0`.
   - `_CALL_SCRATCH` (`ContextVar`), `TurnLedger` (`prompt_shown_refs`), `BeforeToolRegistry` (`read_before_write_memory_hook`), неразрушающее сжатие `res#N` (`keep_tail = max(6, last_round_tools)`, порог `36k`).
   - **Grounding retry (`_detect_ungrounded_claim`):** в **v9.6** расширен детекцией пустых словесных обещаний отправить скрипт/файл или запустить игру/опрос без реального вызова инструмента.
4. **Пост-обработка, `#msg_id` и доставка (`burst_sender.py`, `typos.py`):** `[SILENT]` только для автономных ходов, защита от дублей подписей и пустых бэктиков, 4-слойная проверка `#msg_id` (удалённые ID вычищаются из БД и становятся обычным текстом), HTML-рендер с `<blockquote expandable>`, нативные цитаты UTF-16, опциональные ~7% опечатки (`clean_text` в БД) и `PartialSendError`.

> [!WARNING]
> В `tests/test_v78_perf_and_timeouts.py` проверяется буквальный исходный код `SlavikUserbot._generate_and_send_reply` (`ro_sem = asyncio.Semaphore(6)`, `base_to = 420.0 if item["fn"] == "python_repl" else 150.0`, отсутствие `_match_skill_hint`), а `tests/test_audit_fixes.py::test_h1_static_ast_signatures` валидирует все `self.*` и кросс-модульные сигнатуры.

---

## Связанные страницы
- [Агентные инструменты (50), батчинг, SandboxWarmPool и навыки](./tools-sandbox-and-skills.md)
- [Наблюдаемость, 6-фазный Waterfall, Экзамен 20/20, Shadow Bench (170) и ИИ-Оценщик](./observability-exams-and-ai-reviewer.md)
- [Технический долг, архитектурные риски и дорожная карта](../governance/tech-debt-risks-and-roadmap.md)
