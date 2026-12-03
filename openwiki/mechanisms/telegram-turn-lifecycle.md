---
type: "Механизм"
title: "Жизненный цикл сообщения и хода агента"
description: "Сквозной путь сообщения от Telethon и триггеров (direct / spontaneous / Decision-1) через PromptAssembler (KV-cache), тул-луп с TurnLedger и res#N, проверку ссылок #msg_id до антибан-отправки AntiBanSender и записи трейса."
tags:
  - telegram
  - turn-lifecycle
  - prompt-cache
  - tool-loop
  - anti-ban
  - harness
verified:
  - by: openwiki/0.9.0
    at: 2026-12-03T15:16:21.767Z
sources:
  - id: openwiki-source-741bfac34f4a47f4116717f8
    resource: repo://slavik_bot/burst_sender.py
  - id: openwiki-source-45f8a4fb61c9aa93dc5b7d83
    resource: repo://slavik_bot/commands.py
  - id: openwiki-source-1e363b4b117e01c310d34333
    resource: repo://slavik_bot/harness.py
  - id: openwiki-source-0cb03aa83b4f01cab24bb409
    resource: repo://slavik_bot/prompt_assembler.py
  - id: openwiki-source-6073f7d77755812a5dc07983
    resource: repo://slavik_bot/tg_client.py
  - id: openwiki-source-8a5a386f99608b5444bca4d8
    resource: repo://slavik_bot/typos.py
  - id: openwiki-source-3e993daaf7d98d86822a2391
    resource: repo://tests/test_v78_perf_and_timeouts.py
generated: { by: "antigravity", at: "2026-12-03T15:16:21.767Z" }
---

# Жизненный цикл сообщения и хода агента

> **Аналогия:** представь живой разговор за большим столом. Сначала Славик **слышит** каждую реплику и тихо записывает её в память и поиск (даже если его не звали). Затем **решает, нужно ли отвечать** (позвали напрямую, команда `/сл...`, случайный шанс или `Decision-1`). Если решил ответить — проверяет **очередь и лимиты**, садится за стол этого чата (`_chat_lock`), **собирает контекст** так, чтобы не перечитывать прошлую историю заново (KV-cache), **проходит цикл размышлений и инструментов** (до 50 шагов / 600 секунд), **перепроверяет свои ссылки `#msg_id`** на реальность, аккуратно **печатает короткими пузырями** через антибан-фильтр и в конце складывает полный отчёт в бортовой самописец.

---

## Сквозная диаграмма последовательности одного хода

```mermaid
sequenceDiagram
    autonumber
    participant TG as Telegram MTProto (Telethon)
    participant BOT as SlavikUserbot (tg_client.py)
    participant CMD as CommandHandler (commands.py)
    participant Q as QuotaManager (quotas.py)
    participant MEM as MemoryEngine (System 1)
    participant ASM as PromptAssembler
    participant LLM as LLMClient
    participant TOOL as ToolExecutor + Harness
    participant SEND as AntiBanSender (burst_sender.py)
    participant OBS as Telemetry + Diagnostics

    TG->>BOT: Входящее сообщение / альбом
    BOT->>BOT: Фильтр игнор-листа → сохранение в SQLite + vec_index
    alt Команда /сл... или .сл...
        BOT->>CMD: Обработка команды напрямую (минуя LLM-ход)
        CMD->>SEND: Ответ командой
    else Обычное сообщение
        BOT->>BOT: _classify_trigger(): direct | spontaneous | context_ai (Decision-1)
        BOT->>Q: Анти-флуд _user_inflight + check_and_consume('msg')
        Q-->>BOT: QuotaDecision (автономные ходы → за счёт owner_id)
        BOT->>BOT: Захват _chat_lock(chat_id) + telemetry_scope(turn_id)
        BOT->>MEM: resolve_sliding_window() + recall_system1() ≤ 50ms
        MEM-->>BOT: Окно 50..66 сообщ., stable_world_block, факты/портреты
        BOT->>ASM: assemble_chat_messages(static_sys, stable_world, history, volatile_tail)
        ASM-->>BOT: AssembledPrompt (prefix_hash, dynamic_hash)
        loop До MAX_TOOL_STEPS=50 или MAX_TURN_WALL_SEC=600s
            BOT->>LLM: chat_complete(messages, tools, session_key=chat_X)
            LLM-->>BOT: content + reasoning + tool_calls
            opt Есть tool_calls
                BOT->>TOOL: BeforeToolRegistry + read-only parallel (Semaphore 6) / mutating seq
                TOOL-->>BOT: ToolOutcome → TurnLedger + res#N handles
            end
        end
        BOT->>BOT: Grounding retry (до 1) + [SILENT] opt-out + чистка дублей
        BOT->>TG: Пакетная проверка #msg_id (Layer 3+4) → удаление мёртвых ID из БД
        BOT->>SEND: send_burst(chunks, quotes, HTML, optional typos)
        SEND->>TG: typing + глобальный лимит 14/мин + FloodWait guard
        BOT->>OBS: evaluate_turn_anomalies() + save_turn_trace() + фоновые задачи MemoryManager
    end
```

---

## Этапы жизненного цикла по шагам

### 1. Приём события, команды и классификация триггера (`tg_client.py`, `commands.py`)
1. **Игнор-лист и индексация:** на входе отсекаются пользователи из `ignored_users` (кроме владельца Owner). Текст и медиа (сгруппированные альбомы до 4 файлов описываются параллельно через `_describe_incoming_media`) сохраняются в `messages` и индексируются в `HybridVectorMemory`.
2. **Командный контур (`slavik_bot/commands.py`):** все явные команды с префиксом `/` или `.` (`/слвкл`, `/слвыкл`, `/слгайд`, `/слрежим`, `/слигра`, `/слстикер`, `/слсет`, `/слпак`, `/слпин`, `/сларт`, `/слсбор`, `/слначало`, `/слнапомни`, `/слскажи`, `/слтариф`, `/сллимит`, `/слпамять`, `/слзабудь`, `/слудали` и др.) перехватываются `CommandHandler` без запуска основного LLM-цикла. Любые пользовательские строки в HTML-ответах экранируются через `esc_html()`.
3. **Классификация триггера (`_classify_trigger`, `tg_client.py:1356-1453`):**
   - **`direct`:** личка от владельца (или включённая личка), реплай на сообщение Славика, `@username` или совпадение по `trigger_aliases` (с защитой от ложных срабатываний вроде *«слава богу»* или *«дурная слава»*).
   - **`spontaneous`:** если включён `allow_spontaneous` и длина `>= 8`, срабатывает по случайному броску `spontaneous_chance` (независимая пользовательская настройка, сохранена без ограничений).
   - **`context_ai`:** если включён `allow_context_ai`, вызывается `_decide_context_reply()` через `gemini-decision-1` (с защитой от коротких реплик `< 4` симв., других ботов, кулдауном на чат и fail-closed при ошибке API). Для сообщений с пустым текстом, но с медиа, Decision-1 в v9.0 читает уже готовое `media_desc`, а голые неописанные медиа пропускает без траты вызова API (`ctx_skip:bare_media_no_desc`, `tg_client.py:1616`).
   - **Фильтр чужих ботов:** если сообщение начинается с `@mention` аккаунта из `ignored_users`, автономное вклинивание подавляется (`ignored_at_mention`).
   - **Живая реакция на удаление и честный сентимент:** подначка на быстрое удаление сообщения (`tg_client.py:1820-1829`) обёрнута в `telemetry_scope(chat_id=chat_id)` и освобождена от шаблонного клише «поздно, я уже видел ахаха»; для наблюдаемости `chat_feedback` используется естественный классификатор `_classify_feedback_sentiment()` (`tg_client.py:162`, только метрика без влияния на ответы).

### 2. Анти-флуд, квоты и блокировка чата (`tg_client.py:2321-2405`)
- Сначала синхронно захватывается слот `_user_inflight` (анти-флуд «скорострел»), затем вызывается `QuotaManager.check_and_consume()` (подробнее — в [Квоты, тарифные планы и защита от флуда](./quotas-and-antiabuse.md)).
- После прохождения квот захватывается `self._chat_lock(chat_id)`, чтобы ходы в одном чате шли строго по очереди. Внутри лока конфигурация чата перечитывается из БД — если чат выключили командой `/слвыкл` во время ожидания очереди, ход немедленно отменяется (`chat_disabled_during_wait`).

### 3. Сборка кэш-стабильного промпта (`slavik_bot/prompt_assembler.py`)
Главная архитектурная идея `assemble_chat_messages()` (`prompt_assembler.py:80-381`) — **защита KV-кэша OpenCode Go**. В ранних версиях изменчивое время и результаты System 1 приклеивались к первому `user`-сообщению, что обнуляло кэш всей истории на каждом ходе. Теперь раскладка жёстко фиксирована:

| Порядок в `messages` | Блок | Меняется ли между ходами? | Зачем вынесен сюда |
| :--- | :--- | :--- | :--- |
| 1. `system` | `static_sys` (`build_static_system_prompt`) | Нет (байт-в-байт) | Характер персоны, матрица тулов, анти-инъекция, стикеры |
| 2. Первое `user` (преамбула) | `stable_world_block` (L3 культура + L2 ситуации без чисел `heat`) + ранняя история | Редко (раз в несколько часов / сдвиг окна) | Кэшируемый снимок «мира чата» |
| 3. `user` / `assistant` | Шагающее окно истории (`resolve_sliding_window`: `50..66` сообщ., `stride=16`) | Только дописывается в конец | Строгое чередование ролей, санитайзер имён `_safe_display_name` против спуфинга `[владелец]`/`(ты)` |
| 4. Хвост последнего `user` | `volatile_tail`: мета окна, `dyn_ctx` (время `UTC+5`, recall, квоты, статус песочницы, недавние действия), `reply_block`, `skill_block`, текущее `#msg_id` и явное разделение собеседников (`speaker_sep_note` — не приписывать текущему автору слова других участников) | Да (на каждый ход) | Весь динамический контекст в самом конце — весь префикс до него (`prefix_hash`) попадает в KV-кэш! |

Тот же самый `assemble_chat_messages()` используется и в live `tg_client.py`, и в эндпоинте `/api/v2/recall/preview` (принцип Single Authority).

### 4. Агентный цикл инструментов и Runtime Harness (`tg_client.py:2960-3445`, `harness.py`)
Внутри одного хода агент может выполнить до **`MAX_TOOL_STEPS = 50`** шагов в рамках общего потолка времени **`MAX_TURN_WALL_SEC = 600.0` секунд** (либо досрочный выход на `last_step`, если зафиксировано `>= 5` подряд дублей вызовов):
- **Чистый учёт состояния (`slavik_bot/harness.py`):**
  - `_CALL_SCRATCH` (`ContextVar`) изолирует побочные эффекты (`ok`, `raw_out`, `side_effects`) каждого параллельного вызова инструмента под `asyncio.gather`.
  - `TurnLedger` — единый реестр хода (все `ToolOutcome`, `read_refs`, `prompt_shown_refs`, `written_refs`, `sent_media_ids`, `sent_text_ids`, `reactions_sent`, `prefix_hash`/`dynamic_hash`). Поле `prompt_shown_refs` заполняется ID записей (`M-*`, `O-*`, `P-*`), уже показанных модели в `System 1` (`tg_client.py:2933`), без раздувания счётчика `verified_use_count`.
  - `BeforeToolRegistry` проверяет декларативные контракты до запуска тула (активен `read_before_write_memory_hook`, `harness.py:148-177`: разрешает `memory_change(op='supersede'|'merge')` в 1 шаг для записей из `read_refs`, `prompt_shown_refs` или при явном `expected_version`, и блокирует слепую правку непрочитанных фактов).
- **Умный параллелизм и таймауты (`tg_client.py:3260-3430`):**
  - Read-only вызовы выполняются параллельно под `ro_sem = asyncio.Semaphore(6)`; мутирующие — строго последовательно.
  - Внешний таймаут на один инструмент: **`420.0с`** для `python_repl`, **`150.0с`** для остальных (ограничен остатком `MAX_TURN_WALL_SEC`).
  - **Закрепление fallback-модели:** если на шаге 1 сработал fallback на другую модель, `model = used_model` закрепляется на оставшиеся шаги хода, чтобы переиспользовать её KV-кэш.
- **Умное сжатие длинных выводов `res#N` (`tg_client.py:3104-3130`, фикс v9.4):** старые длинные выводы (`> 1400` симв.) сжимаются до превью с сохранением полного текста в `tctx.tool_results["res#N"]` (дочитывается через `get_tool_result`, без рекурсивного пересжатия `[res#...]`), **НО `keep_tail = max(6, last_round_tools)` и порог суммарного объёма `36 000` симв.** гарантируют, что результаты только что выполненного параллельного раунда никогда не сжимаются до того, как LLM прочитает их хотя бы один раз (устранило каскадные 38-туловые петли `get_tool_result`).
- **Grounding retry (`tg_client.py:3131-3155`):** если модель без тулов пытается заявить о действии, которого не совершала (`_detect_ungrounded_claim`), система даёт до 1 повторного шага на исправление.

### 5. Пост-обработка, `[SILENT]` и валидация ссылок `#msg_id` (`tg_client.py:3445-3625`)
1. **Защита от дублей, пустых бэктиков и роботских отчётов:** `_clean_final_text()` (`tg_client.py:4181`) возвращает пустую строку на мусорные артефакты вроде пустых бэктиков (`"``"`), а `_should_suppress_post_reply()` (`tg_client.py:4081`) и `_is_duplicate_of_sent()` гасят как точные дубли, так и перефразированные подписи к уже отправленному медиа (`>= 0.58` пересечения содержательных слов).
2. **Право промолчать (`[SILENT]`):** в автономных ходах (`context_ai` / `spontaneous`), если ничего не отправлено и модель вернула `[SILENT]`, ход тихо завершается с записью `silent_opt_out` в `chat_feedback`. При прямом обращении (`direct`) `[SILENT]` запрещён.
3. **Спасение от пустого ответа:** если не было ни текста, ни медиа/голоса/реакций, ни ошибки — делается один восстановительный вызов LLM без инструментов; если и он пуст, уходит живая заглушка.
4. **Четырёхслойная валидация `#msg_id` (Layer 3 + Layer 4):**
   - `extract_candidate_msg_ids()` вытаскивает все `#id` и ссылки `t.me/.../<id>` на текущий чат вне код-блоков.
   - Подозрительные и несуществующие в `turn_verified_ids` идентификаторы (до 25 штук) пакетно проверяются через `client.get_messages(chat_id, ids=suspect_ids)` (таймаут 4с).
   - Подтверждённо удалённые сообщения **в фоне вычищаются** из `messages`, `vec_index` и `vec_fts` (`delete_messages_by_ids`), а невалидные ID передаются в `render_telegram_html(..., valid_msg_ids=...)` как **некликабельный обычный текст** (защита от битых ссылок — регрессия Toster `#744071`).

### 6. Антибан-отправка, HTML-рендер, цитаты и опечатки (`burst_sender.py`, `typos.py`)
- **Разбивка на пузыри (`split_into_burst`):** короткие разговорные ответы делятся по `||` (вне инлайн-кода `` `...` ``) до `max_burst` пузырей (по умолчанию 3); длинные структурированные ответы (`> 900` симв. или с ```` ``` ````) идут цельно, при превышении `TG_MAX_TEXT = 4000` безопасно режутся `_split_long()` с закрытием и повторным открытием код-блоков.
- **Нативные цитаты (`parse_chunk_quote`):** извлекает `[reply #id]` и `[quote: ...]` / `[quote #id: ...]`, находит точный UTF-16 offset (`_match_quote_in_source`) и отправляет через `InputReplyToMessage` + `SendMessageRequest`.
- **HTML-рендер (`render_telegram_html`):** конвертирует Markdown в Telegram HTML, сворачивает длинные блоки в `<blockquote expandable>`, уважает флаг `allow_tg_links=0` (запрет ссылок `t.me` в строгих чатах).
- **Живые опечатки (`slavik_bot/typos.py`):** `maybe_inject_human_typo()` в ~7% коротких (16–200 симв.) разговорных реплик вносит максимум 1 реалистичную ЙЦУКЕН/QWERTY-опечатку, строго пропуская код, URL, `@mentions`, `/команды`, `#id`, ALLCAPS и имена с заглавной. В БД при этом сохраняется чистый `clean_text`.
- **Глобальная очередь `AntiBanSender`:** общий `asyncio.Lock`, потолок `14 сообщ./мин` (`max_msgs_per_min`), пауза между разными чатами `min_cross_chat_gap_sec = 1.5с`, реалистичный `typing`, обработка `FloodWaitError` (сон до `MAX_FLOOD_SLEEP_SEC = 120с`, иначе `FloodCooldownActive`), откат с битой цитаты/реплая на обычный ответ и `PartialSendError` с уже отправленными чеками.

---

## Последствия изменений в `_generate_and_send_reply` и жёсткие тестовые контракты

> [!WARNING]
> Метод `SlavikUserbot._generate_and_send_reply` — самый чувствительный узел всего проекта. Перед любыми правками в `slavik_bot/tg_client.py` проверь два жёстких тестовых контракта:
>
> 1. **Буквальная инспекция исходного кода в `tests/test_v78_perf_and_timeouts.py:44-49`:** тест читает `inspect.getsource(SlavikUserbot._generate_and_send_reply)` и напрямую проверяет наличие точных строк:
>    - `ro_sem = asyncio.Semaphore(6)`
>    - `base_to = 420.0 if item["fn"] == "python_repl" else 150.0`
>    - констант `MAX_TURN_WALL_SEC == 600.0`, `DEFAULT_EXEC_TIMEOUT_SEC == 150.0`, `RPC_EXTRA_BUDGET_SEC == 360.0`, `MAX_RPC_PER_EXEC == 80`;
>    - отсутствие устаревшего метода `_match_skill_hint` у `SlavikUserbot`.
> 2. **Статический AST-контроль сигнатур в `tests/test_audit_fixes.py::test_h1_static_ast_signatures`:** проверяет соответствие аргументов всех вызовов `self.*` и межмодульных атрибутов. Любое изменение сигнатуры вспомогательных методов или вызов `@staticmethod` некорректным образом немедленно уронит этот тест.
> 3. **Нарушение раскладки `PromptAssembler`:** перенос изменчивых данных (`dyn_ctx`, `now_str`) из хвоста в начало промпта мгновенно обвалит KV-cache hit rate OpenCode Go и поднимет флаг `cache_drop` в телеметрии.

---

## Связи с другими подсистемами

| Связанная страница | Характер связи |
| :--- | :--- |
| [LLM-шлюз, Decision-1, Vision и голосовой контур](./llm-models-and-voice.md) | Вызовы `chat_complete()`, `decision_evaluate()`, `transcribe_audio()` и сборка промптов из `persona.py`. |
| [Память 3.0, ассоциативный граф и гибридный поиск](./memory-3-and-graph.md) | `resolve_sliding_window()`, `recall_system1()` и фоновые задачи `MemoryManager` после завершения хода. |
| [Инструменты, Docker-песочница и кузница скиллов](./tools-sandbox-and-skills.md) | Исполнение `ToolExecutor`, `TOOL_SCHEMAS`, `python_repl` и скиллы `SkillsForge`. |
| [Квоты, тарифные планы и защита от флуда](./quotas-and-antiabuse.md) | Пре-гейт игнор-листа, `_user_inflight` и `QuotaManager.check_and_consume()`. |
| [Телеметрия, биллинг моделей, «Экзамен Славика» и ИИ-Оценщик](./observability-exams-and-ai-reviewer.md) | `telemetry_scope`, события `turn_context_snapshot`/`llm_call`/`link_verify`/`outbound_send`, `evaluate_turn_anomalies()` и `turn_traces`. |
| [Глобальная архитектура и карта подсистем](../architecture/system-map.md) | Роль `SlavikUserbot` как главного оркестратора внутри процесса. |

---

## Подтверждённые факты, наблюдения и рекомендации

### Подтверждённые факты
- Лимиты хода заданы явно в `slavik_bot/tg_client.py:88-89`: `MAX_TOOL_STEPS = 50`, `MAX_TURN_WALL_SEC = 600.0`.
- `AntiBanSender` ведёт ограниченный реестр собственных сообщений `_own_msgs` (до 5 000 записей) для атрибуции реакций и обнаружения удалений (`burst_sender.py:672-686`).
- В `tg_client.py` удалён жёсткий regex-роутер `_match_skill_hint` (контракт v8.6 Agent Freedom — агент сам выбирает инструменты и скиллы).
- Тексты справок `USER_HELP_TEXT` и `ADMIN_HELP_TEXT` (`commands.py:52-104`) актуализированы под **Fish Audio + Gemini TTS** и **Slavik Control Panel** (устаревшие упоминания `v3.0` / `Gemini 3.8` / `Meta Astryx` удалены).

### Наблюдения и техдолг
- `tg_client.py` насчитывает **4 265 строк**, а метод `_generate_and_send_reply` объединяет сборку контекста, цикл LLM/тулов, валидацию ссылок, отправку и финальную запись телеметрии.

### Рекомендации
- При любом рефакторинге `_generate_and_send_reply` сначала запускай `pytest tests/test_v78_perf_and_timeouts.py tests/test_audit_fixes.py`, чтобы не сломать статические и source-инспекционные контракты.
