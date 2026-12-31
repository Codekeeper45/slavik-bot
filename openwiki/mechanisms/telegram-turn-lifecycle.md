---
type: "Механизм"
title: "Жизненный цикл хода в Telegram"
description: "Как Славик собирает контекст (оптимизированный dyn_ctx, lexical-first стикеры), запускает дуэт GPT ↔ GLM (вход + редактура по запросу GLM 5.3 Flash и советник GLM 5.4), динамически подключает Camofox browser и автономный DeepSeek browser_agent и проверяет доставку в нужную тему."
tags:
  - telegram
  - turn-lifecycle
  - speed-engine
  - prompt-cache
  - tool-loop
  - anti-ban
  - harness
  - media-outbox
verified:
  - by: openwiki/0.9.0
    at: 2026-12-31T16:40:10.179Z
sources:
  - id: openwiki-source-f8b29e48a94c1298bd0aa689
    resource: repo://scripts/restart_guard.py
  - id: openwiki-source-fbd7d35a87bbdc08a3c27cb6
    resource: repo://slavik_bot/agent_loop.py
  - id: openwiki-source-60ede288c6c6d8cf5ee7aca3
    resource: repo://slavik_bot/analysis_jobs.py
  - id: openwiki-source-2365acb85802c42426f64ad3
    resource: repo://slavik_bot/art_qa.py
  - id: openwiki-source-db64028135e4ca703ddf1bc9
    resource: repo://slavik_bot/art_run_stages.py
  - id: openwiki-source-db86aa7217494ed65a80064f
    resource: repo://slavik_bot/background_tasks.py
  - id: openwiki-source-741bfac34f4a47f4116717f8
    resource: repo://slavik_bot/burst_sender.py
  - id: openwiki-source-0d397c96fd7841323d21bfac
    resource: repo://slavik_bot/config.py
  - id: openwiki-source-197f34535dca6388944f0f21
    resource: repo://slavik_bot/context_threads.py
  - id: openwiki-source-f43d4f9cb9f48ed2a271d3ea
    resource: repo://slavik_bot/db_messages.py
  - id: openwiki-source-87fcf91706835f3f4393ae2d
    resource: repo://slavik_bot/dm_bridge.py
  - id: openwiki-source-83494e55345253327c7f048d
    resource: repo://slavik_bot/flight.py
  - id: openwiki-source-5bee1ba0f0dcc9b898593168
    resource: repo://slavik_bot/forum_delivery.py
  - id: openwiki-source-1e363b4b117e01c310d34333
    resource: repo://slavik_bot/harness.py
  - id: openwiki-source-cfae25a978c2e119c6290357
    resource: repo://slavik_bot/llm_base.py
  - id: openwiki-source-e1ea0690d48544640a1c53a8
    resource: repo://slavik_bot/llm_chat.py
  - id: openwiki-source-928b3413b1382dde03f80175
    resource: repo://slavik_bot/media_outbox.py
  - id: openwiki-source-b0f4d8584bf8306e6a57cbf7
    resource: repo://slavik_bot/memory_engine/evolution.py
  - id: openwiki-source-3c63c6b5722604aabe07fb0d
    resource: repo://slavik_bot/memory.py
  - id: openwiki-source-fd9b8572eb6ca8cfff24fdd5
    resource: repo://slavik_bot/persona.py
  - id: openwiki-source-720aef2e1b56d594ea969112
    resource: repo://slavik_bot/proactive_scheduler.py
  - id: openwiki-source-d80d53d8f649e42caaa489dd
    resource: repo://slavik_bot/project_handoff.py
  - id: openwiki-source-486eeefc357d351819967521
    resource: repo://slavik_bot/project_runtime.py
  - id: openwiki-source-0cb03aa83b4f01cab24bb409
    resource: repo://slavik_bot/prompt_assembler.py
  - id: openwiki-source-512de4c01c3489ab83e91663
    resource: repo://slavik_bot/quotas.py
  - id: openwiki-source-330d820bd083c517b1d00e1c
    resource: repo://slavik_bot/scenes.py
  - id: openwiki-source-aff942a1f1a815aa6626d740
    resource: repo://slavik_bot/style_coach.py
  - id: openwiki-source-6073f7d77755812a5dc07983
    resource: repo://slavik_bot/tg_client.py
  - id: openwiki-source-e8c633518ddab69277d0fff5
    resource: repo://slavik_bot/tg_core.py
  - id: openwiki-source-bb2fa7d0596062cc6700d27f
    resource: repo://slavik_bot/tg_media.py
  - id: openwiki-source-30b3aaff85a4b8d876d3c00d
    resource: repo://slavik_bot/tg_series.py
  - id: openwiki-source-03a432a28c6e74b1fc8594d5
    resource: repo://slavik_bot/tg_triggers.py
  - id: openwiki-source-fa3ca4fafceac0daf184c75a
    resource: repo://slavik_bot/tool_domains/archive_scan.py
  - id: openwiki-source-c0dfc5d1a2de1905e89ac3fd
    resource: repo://slavik_bot/tool_domains/browser_files.py
  - id: openwiki-source-939af4e3cbdae21d096bf165
    resource: repo://slavik_bot/tool_domains/browser.py
  - id: openwiki-source-82bab34d2edb9d2cd03da419
    resource: repo://slavik_bot/tool_domains/chat_history_digest.py
  - id: openwiki-source-2634c28d2e6587b408b02aaa
    resource: repo://slavik_bot/tool_domains/dispatch.py
  - id: openwiki-source-6bbdc3fa820fa766b14341f8
    resource: repo://slavik_bot/tool_domains/primitives.py
  - id: openwiki-source-da826c48c486675b27848930
    resource: repo://slavik_bot/tool_domains/toster_archive.py
  - id: openwiki-source-91dfd3ab435dca4d3713e40c
    resource: repo://slavik_bot/tool_domains/web_dispatch.py
  - id: openwiki-source-b3b7dc440ed76453e24852aa
    resource: repo://slavik_bot/tool_domains/work_plan.py
  - id: openwiki-source-d2fee580b7705edc07a28094
    resource: repo://slavik_bot/tools.py
  - id: openwiki-source-434bc46948d6f4594d3788f7
    resource: repo://slavik_bot/turn_context.py
  - id: openwiki-source-e7e76bef5eae0971e741916f
    resource: repo://slavik_bot/turn_delivery.py
  - id: openwiki-source-1dbdbb521e5abe1bfcf3cf99
    resource: repo://slavik_bot/turn_epilogue.py
  - id: openwiki-source-7650c3e1f2f5c0f16127e1ef
    resource: repo://slavik_bot/turn_gather.py
  - id: openwiki-source-36a5b2ad03575cedd8ee0f08
    resource: repo://slavik_bot/turn_loop.py
  - id: openwiki-source-0efd4295fe2d3d21764eb093
    resource: repo://slavik_bot/turn_prompt.py
  - id: openwiki-source-679a9230afdee75b2ad91a44
    resource: repo://slavik_bot/turn_recall.py
  - id: openwiki-source-cb4c7b470941c5dd3529e725
    resource: repo://slavik_bot/work_projection.py
  - id: openwiki-source-59dd0f0ef33669b767e29bf1
    resource: repo://slavik_bot/work_state.py
  - id: openwiki-source-d7df9616036eb63fa65ebe68
    resource: repo://slavik_bot/work_store.py
  - id: openwiki-source-87fea9755426fa8dc4708820
    resource: repo://tests/_source_sets.py
  - id: openwiki-source-fa5cf57af13032f516c18c2a
    resource: repo://tests/test_v400_wave2_dm_and_helium_fallback.py
  - id: openwiki-source-cc4ae8193e58df62410ff28a
    resource: repo://tests/test_v410_w0_w11_batch_and_ledger.py
  - id: openwiki-source-3e993daaf7d98d86822a2391
    resource: repo://tests/test_v78_perf_and_timeouts.py
generated: { by: "codex", at: "2026-12-31T16:40:10.179Z" }
---

# Жизненный цикл хода в Telegram, контекст и антибан-доставка

Включённый v35 запускает Appraisal в фоне и фиксирует состояние перед сборкой контекста коуча. При опоздании оценки используется сдержанный вариант прошлого состояния. Поздняя запись защищена проверкой версии и номера сообщения.

При запуске прогреваются до восьми активных чатов. В v34.4 часть подготовки идёт параллельно. После сбора исходных данных задачи S1 и оригиналов артов перекрывают обработку локального контекста. GLM ждёт память и ассоциации, затем пересекается со сборкой контекста Terra. Для оценки эффекта смотрите время до первого шага и факт доставки совета отдельно. Длительность фоновой задачи может выходить за пределы ожидания первого шага.


Для диагностики одного хода свяжите идентификатор входного сообщения с темой, автором, трассой и фактическими ID исходящих сообщений. Принятый запрос на генерацию или анализ ещё не гарантирует доставку.

## План работы и глубина рассуждения в v41.2

В `work_plans` план принадлежит автору в конкретном чате и теме. Время с создания и с последнего изменения показано в секундах (`age_sec`, `idle_sec`). У активного плана срок с последней записи составляет 900 секунд, у `awaiting_confirmation`, `suspended` и `delegated` — сутки. При передаче [проекту](./tools-sandbox-and-skills.md) срок обновляется. Для `complete` и `cancel` без ID подходит только единственный активный план в этой области. Запись сравнивает ревизию, даже если вызывающая сторона её опустила.

Режим по умолчанию — `auto`. Новая установка использует `medium` без явного выбора. Ручное значение сохраняет приоритет. Ответ `work_plan` сообщает `effort_mode` и `effort_applied`. Запрошенный уровень активного плана хранится в `plan_json` как `plan_effort`. В течение хода он действует до смены или завершения. Однократная настройка `effort_scope="once"` меняет один вызов. Обычная загрузка состояния в новом ходе не активирует прежний уровень. Для ответа на предложение действует `resume_effort` на шаге 0. При передаче в фон воркер восстанавливает выбранный план по `work_plan_ref`, а при отсутствии его уровня на первом шаге доступен `resume_effort`.

Счётчик повторов опирается на `duplicate` вызова. Успешные и неуспешные запуски Python с BatchManifest доступны для разбора в SkillsForge. В общей трассе чата аргументы и текст таких запусков скрыты.

## Факты раунда и подтверждения доставки (v41, W1.1)

После выполнения пачки `AgentLoop._commit` передаёт в `TurnLedger.record_round` все вызовы в порядке модели. `CallFact` хранит статус отдельного вызова и подтверждённые ID. `RoundFacts` сохраняет их вместе. Если исполнитель уже записал `ToolOutcome`, его эффекты повторно не учитываются. При ошибке JSON, внешнем таймауте или пропуске запуска цикл заполняет пробел в журнале.

Пример из `tests/test_v410_w0_w11_batch_and_ledger.py` — в одном раунде голос доставлен, арт принят в очередь, поиск завершён. Сводка сохраняет все три факта при перестановке вызовов. Флаг `allow_empty` разрешает пустой ответ на уровне транспорта.

Ошибка второго файла совместима с квитанцией первого. Она остаётся видимой при `partial` и `uncertain`. В журнале артефактов только положительный `msg_id` означает доставку. Для отправленных и подготовленных файлов отдельно приводятся общее число и последние восемь записей. Для [пакета RPC](./tools-sandbox-and-skills.md) есть отдельный журнал операций. [Метрики кэша](./observability-exams-and-ai-reviewer.md) относятся к шагам модели.

## Инициативное ЛС из группы в v40.0

Модель выбирает участника и состав пакета. Динамический инструмент `send_dm` принимает адресата `user`, внутреннее основание `reason` и хотя бы один вид содержимого. В одном вызове возможны текст, до десяти пересылок и до десяти вложений. При исходном ЛС, включая доступ из него к общей группе, и при запуске Shadow исполнитель отклоняет отправку.

```mermaid
flowchart TD
    G["Групповой ход"] --> R["Резерв dm_turns на адресата и исходную реплику"]
    R --> M["Актуальное членство и права"]
    M --> T["Текст через send_burst"]
    T --> F["Пересылки через run_action_safe"]
    F --> A["Вложения через send_file_safe"]
    T --> D["Квитанции в ЛС"]
    F --> D
    A --> D
    D --> S["Общий delivery_group_id и итог пакета"]
```

Отсутствующие части пропускаются. Проверка членства не использует старый кэш при сбое Telegram. Учитываются игнорирование и `dm_opt_out`. После PeerFlood действует пауза 1800 секунд. Для отправки из группы действуют следующие границы.

| Адрес | Проверка |
|---|---|
| `forward_msg_ids`, `msg:#id`, `#id` | Чат и ID сообщения, защита от пересылки, отзыв источника, игнорирование автора. Перед нативной пересылкой медиа повторно сверяется версия сообщения. |
| `vault:id`, `V-id` | Только сейф исходной группы, даже если включена межчатовая видимость. |
| `ws:path`, `/workspace/…` | Текущая область песочницы, проверка открытого файла через `safe_read_workspace`. |
| `img#N` | Байты из `ObservationStore` этого хода с проверкой происхождения из сообщения или сейфа. |
| `avatar:@name` | Текущее фото подтверждённого участника. Исторические индексы пока недоступны. |

[MediaEgressGate](./visual-refs-art-and-safety.md) проверяет визуальные данные по байтам даже при отправке документом и при нативной пересылке. Режим 18+ требует разрешения в обоих чатах. Для нового ЛС он выключен. У видео и анимации требуется подтверждение проверки нескольких кадров. TGS отклоняется.

Первый подтверждённый ID открывает ЛС. Ответ содержит `dm_msg_ids`, `delivered`, `failed` и `unanswered_turns`. При частичной доставке возвращается `partial`. Пустой ID не подтверждает отправку. ID ЛС не входят в список отправок группы. [Учёт ходов в SQLite](../reference/database-and-state.md) отделяет исход отправки от числа доставленных частей. Локальные тесты используют имитацию Telegram.

## Живые сообщения и подтверждения доставки в v39.0

Для живого сообщения автора `_handle_incoming` передаёт время Telegram в `ingest_live_message`. Квитанция содержит предыдущий ID и время автора в чате, разрыв в секундах и счётчик сообщений. При отсутствии предыдущей записи разрыв неизвестен. Дубликат или сообщение, пришедшее вне порядка, не увеличивает счётчик.

Серия хранится отдельно по чату, теме и автору. `ingress_series_facts` собирает последовательность до указанной реплики с учётом `SERIES_WINDOW_SEC`. Пауза перед серией относится к первому сохранённому сообщению этой серии, даже когда Славика позвали только в третьем. Объём наблюдения ограничен кольцевым буфером. Признак `truncated` отмечает потерю начала на границе буфера.

Результат отправки получает запись в [журнале квитанций](../reference/database-and-state.md). Фоновые арт, синтез речи и делегированная задача указывают ID операции и исходной реплики. Регистрация операции и подтверждение адреса доставки происходят раздельно. Привязка реального задания к `OperationRegistry` позволяет [отменить работу при стирании](./memory-3-and-graph.md).

## Проверка источников в v32.2

При разборе ответа проверь, что именно прочитала модель. Сводка чата показывает пропущенные диапазоны и границы первой дочитки. В [архиве](./tools-sandbox-and-skills.md) параметр `video` в кавычках ограничивает поиск фразой в заголовке. Для больших ZIP и 7z Славик может прочитать каталог по началу и концу файла. Это даёт имена файлов без проверки их содержимого.

В цепочке [правок](./visual-refs-art-and-safety.md) стрелка ведёт от первой ссылки на исходник к результату. Для новой композиции `generate_art` принимает `composition` со значением `glm`, `muse` или `solo`. При правке изображения или в режиме solo этап поиска идеи пропускается. Проверка правки учитывает явную оценку сохранности соседних объектов. Для GIF можно вызвать `send_sticker(kind="gif", preview=true)`, сверить описание и отправить выбранный `doc_id`.

## Проверка хода в v32.1

Сначала сверь тип входящего сообщения. Telegram отмечает пересылку отдельно от комментария. В сохранённой реплике остаётся адрес скрытой ссылки, в том числе с первого символа.

После подготовки общей памяти GLM работает параллельно со сбором контекста для Terra. В [телеметрии](./observability-exams-and-ai-reviewer.md) сравни поля `style_coach_generated` и `style_coach_ok`. Первое означает, что совет готов. Второе означает, что его добавили в запрос основной модели. Этап указан в `style_coach_delivery_stage`. По этим полям нельзя судить, согласилась ли модель с советом.

У [фонового поручения](./tools-sandbox-and-skills.md) статус `waiting_art` означает, что воркер закончил работу и ждёт квитанций. В `art_delivery` виден исход по каждому рисунку. Для адресной правки передай `art_job_id` при вызове `background_task` с действием `note`. Без адреса при нескольких рисунках уточнение увидит воркер. [Визуальная проверка](./visual-refs-art-and-safety.md) с неполной расшифровкой или без проверки соседей при правке не подтверждает успех.

В архиве сначала проверь `pagination_stable` и `remaining_videos`. У незавершённого прохода нет стабильного смещения. Для карты иллюстраций страницы в `web_extract` доступен `include_images`.

## Разбор результата в v28

Перед обновлением запусти `scripts/restart_guard.py`. Во время сжатия истории он учитывает события начала и завершения сводки для каждого чата, в том числе при отмене задачи.

В панели открой сцену по ссылке на сообщение или номеру хода. Сначала сравни исходное поручение и поправки с тем, что увидели обе модели. У `analysis_job` есть версия, текущая стадия, число собранных и разобранных сообщений, время ожидания и последние поправки. Чтобы сравнить выводы с сообщением другого участника, вызови `add_source` с `message_id` и `instructions`. Для готового отчёта этого автора используй `compare`. Повтор идентичной правки из того же сообщения сохраняет версию.

Квитанцию `chat_update` смотри отдельно от остальных сообщений. Время до первой квитанции включает запись в журнал. Успешный вызов инструмента, постановка задания в очередь и доставка имеют разные статусы. Сверяй тему и родительское сообщение по результату чтения Telegram. При отсутствии данных проверка остаётся открытой. Расход токенов, ошибки и сигналы для оценки выполнения разделены. Полноту и юмор оценивает экзаменатор вручную.

[Инструменты и тетрадь](./tools-sandbox-and-skills.md) · [Редактура](./llm-models-and-voice.md)

## Наблюдение за ходом в v16

Сообщение получает идентификатор до выбора ответа. После проверки чата в запись попадает контекст запроса. В ходе длительной работы реплика того же автора в той же теме без ссылки видна как возможное уточнение. Её идентификатор не помечается автоматически отвеченным. Славик самостоятельно определяет связь с задачей. [Сцена](./observability-exams-and-ai-reviewer.md) связывает исходный ход и отдельные фоновые операции через task_id.

## Что изменилось в v15

**Память о себе.** По тексту обращения Славик ищет до двух активных записей о себе в общей памяти и памяти этого чата. Они дополняют раздел «О себе». Настройка `self_growth_enabled=0` приостанавливает добавление и обновление взглядов через `upsert_evolution_entry` кроме импорта прежних записей. Существующая история доступна для чтения.

**Контекст.** Воспоминания для коуча ограничены источниками, доступными Terra. Уточнения и правки того же автора поступают в рабочий контекст через `TurnUpdates`. Для адресации служит `delivery_target`. Он меняет адрес последующих публикаций в текущем чате, сохраняя исходную тему поиска. В квитанции `ok=null` означает отсутствие подтверждения. Проверка не повторяет отправку.

**Долгий разбор.** При прямом обращении модели доступен `analysis_job`. У задания есть автор, чат, границы выборки и адрес результата. Снимок, промежуточные заметки и отметки об удалении сохраняются в SQLite вместе с очередью. Фоновый обработчик запускается после авторизации Telegram. Ограничение провайдера откладывает следующую попытку на том же маршруте.

```mermaid
flowchart LR
  A[Запрос] --> B[Снимок истории]
  B --> C[Разбор порциями]
  C --> D[Сводка]
  D --> E[Проверка прав и адреса]
  E --> F[Отправка]
  F --> G[Проверка ID в Telegram]
  G --> H[Готово или проверка адреса]
  F --> I[Неизвестный исход при сбое]
  E --> J[Приостановлено]
```

При `blocked` требуется устранить причину и вызвать `resume`. Сбой в `sending` переводит задание в `uncertain`. Перед любым повтором нужно сверить фактические публикации и расход квоты. Остановленная или незавершённая задача остаётся видимой в `status`.

## Внешность в ответах на старые сообщения

Если исходного фото, стикера или картинки-файла ещё нет в базе, при обычном ответе Славик сначала сохраняет исходное сообщение. Так Vision может сразу связать внешность с источником. Когда описание готово, Славик обновляет только поле описания. Повторная запись медиа не запускает очистку истории.

## Дуэт GPT ↔ GLM (`@HuntYourMind+`) в ходе

Обычный ход и инициатива по расписанию используют одно ядро Славика (`SLAVIK_DEEP_PROMPT`). [Настройки дуэта](./llm-models-and-voice.md) действуют независимо от Decision-1. Отдельная разметка сохраняется для кнопок бота и обращений без упоминания.

- **Pre-turn (`tg_client.py#L4677-L4761`):** GLM (`opencode-go/glm-5.3-flash`) получает реплики, частоту повторов, до трёх популярных ответов из чата, связи реплая, локальные визуальные наблюдения и краткие воспоминания с видимыми для Terra ссылками (`shared_recall`). Совет GLM размещается в хвосте запроса (`format_style_coach_tail_block`), не ломая KV-кэш.
- **Консультация во время хода (`style_consult`):** в режиме `style` направляется через `dispatch.py#L82-L166` на `style_consult_model` (по умолчанию `opencode-go/glm-5.4`, с учётом по-чатового override и флага 18+ `allow_nsfw`) и помогает строить живые догадки по неполному контексту.
- В группе Terra может запросить одну идею через `style_consult(mode="muse")`. Шлюз получает цель, факты и черновик из аргументов. Если совет недоступен, запрос к другому провайдеру не уходит.
- **Финальное решение.** Terra при необходимости вызывает `style_consult(mode="style")` с черновиком и фактами. Окончательный ответ остаётся в основном цикле Terra.

Обёртка `execute` передаёт аргументы в `execute_detailed`. Ключ кэша и тип операции определяются при обработке результата вызова через `execute_outcome`.

## Внешний браузер Camofox и автономный субагент `browser_agent`

При доступности локального сервиса (`browser.available()` и вне исторического прогона) `tg_client.py#L4915-L4917` динамически добавляет к `turn_tools` **оба** инструмента — `browser` и `browser_agent`, не расходуя базовый бюджет `TOOL_SCHEMAS`.

- **`browser` (`slavik_bot/tool_domains/browser.py` + `deploy/browser/actions.mjs`):** быстрые ручные действия в Camofox (`open`, `navigate`, `read`, `find`, `links`, `snapshot`, `click`, `type`, `press`, `hover`, `select`, `scroll`, `scroll_to`, `wait`, `wait_text`, `batch` до 8 шагов, `vision`, `screenshot` с поддержкой `crop`, `media`, `download`, `play`, `tabs`, `close`). При таймауте `snapshot` включается автоматический DOM-фоллбэк (`_dom_fallback`). Ответы страниц всегда оборачиваются в `wrap_untrusted`, а повторные вызовы `browser` и `browser_agent` не блокируются дедупликатором.
- **`browser_agent` (`slavik_bot/tool_domains/browser_agent.py`):** автономный многошаговый субагент на DeepSeek (`browser_agent_model`, по умолчанию `opencode-go/deepseek-v4.1-flash`). Работает в режиме `mode="sync"` (до 55 с / 12 шагов) или `mode="background"` (до 175 с / 20 шагов, лимит 2 активные задачи на чат, управление через `action="status"` / `"cancel"`), принудительно держит `send=False`, защищает чужие вкладки и автоматически закрывает все открытые собой вкладки в `finally`. По завершении фоновой задачи `BrowserAgentManager._deliver_completion` синтезирует ответ голосом Славика (Terra) и доставляет в исходный `chat_id` / `thread_id` / `reply_to` (при наличии скриншота — отправляет артефакт через `browser_files.deliver`).
- **Файлы браузера (`browser_files.py`):** скриншоты, медиа и скачивания до 25 МБ хранятся 30 минут по actor-scope (`chat_id`, `thread_id`, `sender_id`) и отправляются по `artifact` через штатную доставку или экспортируются в `/workspace` при `workspace=true`.
- **Игры и визуальный режим:** `open(visual=true)` пропускает построение дерева доступности; `media` сообщает границы холстов; `play` выполняет последовательность координат, кликов, штрихов и клавиш в `deploy/browser/actions.mjs`.
- **Установка Camofox:** образ `slavik-browser:1.13.0-4` собирается из `deploy/browser` и поднимается через `sh deploy/browser/install.sh` (ключ в `~/.config/slavik-browser/access`, локальный порт `127.0.0.1:9381`, сетевые ограничения применяются в контейнере до запуска браузера).

## Доставка при удалении сообщения

Для ответа внутри темы Славик передаёт Telegram и номер сообщения, и номер темы через `top_msg_id`. Если собеседник успел удалить сообщение, Telegram может опубликовать ответ в той же теме. В общем разделе и при отправке прямо в корень дополнительное поле отсутствует. При повторной попытке без цитаты тема сохраняется.

После обычного текстового ответа в отдельную тему бот сверяет отправленные сообщения с Telegram. Квитанция хранит целевую тему отдельно от фактической. Если прочитать сообщение не удалось, фактическая тема и результат проверки остаются неизвестными. При расхождении история получает фактическую тему. Повторной публикации при проверке нет.

Если между сообщением и ответом на него вклинились другие участники, обе модели получают номера их реплик отдельно от сообщений текущего автора.

## Факты для реплики

Участие в разговоре и выбор шутки остаются за моделями. Terra и GLM получают ссылки на предыдущие сообщения того же автора в теме, а при наличии совпадений и [локальные визуальные наблюдения](visual-refs-art-and-safety.md). Ассоциации могут связать несколько фактов. Использовать их в каждой реплике не требуется.

## Сквозная диаграмма одного хода

```mermaid
sequenceDiagram
    autonumber
    participant TG as Telegram MTProto (Telethon)
    participant BOT as SlavikUserbot (tg_client.py)
    participant DB as SQLite
    participant Q as QuotaManager (quotas.py)
    participant MEM as MemoryEngine (RO WAL System 1)
    participant ASM as PromptAssembler
    participant LLM as LLMClient (llm_chat.py)
    participant TOOL as ToolExecutor + WarmPool
    participant SEND as AntiBanSender (HTML + tg://user?id=)
    participant OBS as 6-Phase Waterfall + Diagnostics

    TG->>BOT: Новое сообщение автора
    BOT->>DB: ingest_live_message
    DB-->>BOT: IngressReceipt
    BOT->>BOT: Сохранение квитанции серии
    BOT->>BOT: Игнор-лист (ЛС, группы, команды, реплаи) → SQLite + ContextEnrichment → _classify_trigger()
    BOT->>Q: _user_inflight + check_and_consume('msg')
    BOT->>BOT: _chat_lock(chat_id) + telemetry_scope(turn_id) [pre_turn_db_ms]
    BOT->>MEM: resolve_sliding_window() + lock-free RO recall_system1() [recall_ms]
    par Общая память готова
        BOT->>LLM: Запросить совет GLM
    and Контекст Terra
        BOT->>BOT: Загрузить темы форума и карточки решений
    end
    BOT->>ASM: assemble_chat_messages(static_sys, stable_world, history, dyn_ctx)
    loop До MAX_TOOL_STEPS=50 / MAX_TURN_WALL_SEC=900s (video_director=600s, python_repl=420s)
        BOT->>LLM: chat_complete(effort=consume_step_effort, prompt_cache_key) [llm_ms]
        opt Есть tool_calls
            opt По выбору модели в группе
                BOT->>LLM: Запросить идею Muse через style_consult
            end
            BOT->>TOOL: AgentLoop, до шести параллельных чтений [tools_ms, sandbox_boot_ms]
            TOOL-->>BOT: Результаты и подтверждённые отправки
            BOT->>BOT: TurnLedger.record_round и сводка всей пачки
        end
    end
    BOT->>BOT: Grounding retry + [SILENT] (read-only vs mutating) + 4-слойная валидация #msg_id + text_integrity
    BOT->>SEND: send_burst(..., already_typed_ms=gen_ms, HTML + tg://user?id=) [sender_pacing_ms]
    BOT->>BOT: Сверить явный адрес и тему ответа
    BOT->>OBS: evaluate_turn_anomalies() + save_turn_trace(phases_json)
    Note over BOT: _idle_sleep_scheduler() запускает Daily Sleep Cycle только при 0 активных ходов ≥90с
```

---

## Speed Engine и ключевые механизмы жизненного цикла (`v10.3`)

1. **Ветко-центричный контекст Decision-1 и авто-история артефакта (`slavik_bot/context_threads.py`, `v11.0`):**
   - `build_decision1_thread_state()` (`context_threads.py#L45-L170`) поднимает цепочку предков реплая (до 4 хопов из БД + разрешение 1-хоповых целей в последних репликах) и явно размечает строки как `[ЭТА ВЕТКА #id]` против `[ПАРАЛЛЕЛЬНАЯ ТЕМА #id]` с указанием `-> #id Автор («сниппет»)` и `Раздел форума`, исключая путаницу параллельных тем (`#2257`).
   - В `_decide_context_reply()` (`tg_client.py#L2177-L2505`) перехватывается `DecisionProviderCooldownError` и логируется отдельно как `decision="provider_cooldown"` (а сетевые сбои как `decision="provider_error"`), а `db.get_behavior_summary()` (`db.py#L3730-L3755`) выводит `decisions.context_ai_health`, где `effective_reply_rate_pct` считается строго по `reply / (reply + skip)` без смешивания отказов провайдера с осмысленной тишиной.
   - `build_reply_thread_and_artifact_block()` (`context_threads.py#L173-L258`) разворачивает до 3 уровней предков в `reply_block` и автоматически прикрепляет блок `### ИСТОРИЯ ТВОЕГО АРТЕФАКТА (#mid)` (исходный запрос, `edit_mode`, модель, рефы, `qa_verdict`), когда пользователь отвечает на собственный сгенерированный арт Славика (`art_generations`), и **не срабатывает** на чужие картинки (контрольный кейс `#2098–2109`).
2. **Dedicated Read-Only WAL SQLite Pool (`db.py`, `memory_engine/engine.py`):** `Database._ro_conn` и `MemoryEngine._own_ro_conn` снимают блокировку System 1 recall от фоновых записей (`p95 < 10мс` в тестах).
2. **Усилие рассуждения и кэш запроса.** При `auto` без выбранного усилия шага или плана `choose_adaptive_reasoning_effort` берёт значение по умолчанию независимо от текста. Если оно пустое или равно `auto`, используется `medium`. Слой [LLMChat](./llm-models-and-voice.md) добавляет `prompt_cache_key` для запросов сессии к CliProxy и может повторить запрос без этого поля после HTTP 400.
3. **Предпрогрев `SandboxWarmPool`, `media_outbox` и System 1 (`tg_client.py#L506-L582`), Idle-Gated Sleep Cycle и ночной «Сон»:** при старте `SlavikUserbot.start()` включает `_prefer_bg_cold_dense = True` и запускает фоновый прогрев `memory_engine.warm_active_chats(limit=8)`, при авторизации (`_on_authorized`) поднимает standby-контейнер песочницы и фоновый тикер отложенной доставки медиа `run_outbox_ticker(self)` (`media_outbox.py`), а планировщик `proactive_scheduler.run_idle_sleep_scheduler` (только когда 0 активных ходов ≥90с) выполняет консолидацию памяти и запускает `run_chat_dream()` (`memory_engine/dream.py`) **строго** для включённых чатов с `chats.dream_enabled == 1` (не чаще 1 раза в сутки).
4. **Контекстное обогащение (`context_enrichment.py#L326-L420`) и on-demand STT:** `ContextEnrichmentEngine` подгружает контекст веток и реплаев, а если участник ответил на нерасшифрованное голосовое или видео-кружок (`video_note`), бот делает on-demand STT с очисткой старых метаданных без двойных префиксов (до 700 симв.).
5. **Метка ручных сообщений владельца (`tg_client.py#L1254-L1285`, `prompt_assembler.py#L133`):** сообщения, отправленные вручную Embro с аккаунта Славика, помечаются как `Embro (с аккаунта Славика)` и сохраняют эту метку во всех форматтерах (`PromptAssembler`, `memory.py`, `style_coach.py`) без затирания в обычный `Embro`.
6. **Последовательный контекстный пайплайн, Zero-Wait Overlap Typing, 6-фазная телеметрия и фазы живой памяти (`v10.7`):**
   - Каждое входящее текстовое сообщение обновляет затухающий фокус внимания `self.associations.observe_message()` (zero LLM).
   - На этапе пре-хода **Stage 1 (~10–25 мс локально)** сначала выполняются `recall_system1()` (с `enable_graph=True`, `enable_local_dense=True`, бюджетом портретов `2 200` симв.) и `self.associations.surface_associations()` (семантический dense + 2-хоповый граф + `relationship_events` + вторичный `self_*` + опциональный локальный FTS5-подхват `toster_archive` в чатах шоу), а для персоны `slavik` байт-стабильный `SLAVIK_SELF_CORE` кладётся в префикс-кэшируемый `stable_world_block`.
   - **Stage 2 (`tg_client.py#L3934-L4040`):** только после этого вызывается `StyleCoach` (с транспортным таймаутом `12s`, пропуская тривиальные 1–2-словные пинги и буквальные эхо-команды через `should_skip_style_coach_trivial()`), получая в `build_style_coach_context()` уже найденные воспоминания (`recalled_memory`), всплывшие ассоциации (`associations_text`), последние ~8 реплик самого Славика в чате (`recent_bot_replies` для анти-повтора гэгов), подборку стикеров (`matched_stickers`), локальные мемы, `relationship_brief`, топ «золотых» реплик и `capabilities_hint`.
   - Кулдаун ассоциаций и использованного `self_*` лора (`self.associations.mark_used(..., delivered_text=..., opened_refs=...)`, `tg_client.py#L5104-L5120`) ставится **только после реальной доставки ответа** и охлаждает исключительно `cited` / `likely_used` воспоминания (одиночное общее слово `lexical_only` не охлаждается).
   - Проактивные напоминания и инициатива делегируются из `tg_client.py` в `proactive_scheduler.py` (`run_agenda_ticker`, `run_proactive_sweep_once`, `evaluate_proactive_candidate`, `run_proactive_agenda_turn`, `deliver_due_agenda_item`): в `v11.1` при наличии `source_event_id` / `source_loop_id` в промпт хода вставляется блок `### ИСХОДНЫЙ ЭПИЗОД И АВТОР` рядом с последними сообщениями чата, а закрытие обещания происходит в `deliver_due_agenda_item()` только после подтверждённой доставки (`sent_ids` / `sent_via_tools`) или `[SILENT]`.
   - `AntiBanSender` пропускает искусственный сон «печатает...», если генерация уже шла ≥800мс, а `turn_traces.phases_json` фиксирует все 6 фаз тайминга.

---

## Этапы жизненного цикла и инварианты `v10.3`

1. **Приём, игнор-лист и триггеры (`tg_client.py#L1945-L2120`, `commands.py#L890-L950`):**
   - Проверка `is_user_ignored` выполняется **выше** `if is_dm:` в `_classify_trigger`, а также блокирует команды в `commands.try_handle`, корреляцию follow-up, триггеры удаления, некэшированный `reply_to_message` и вырезает инлайн `[reply #id]`/`[quote #id: ...]` на сообщения из ЧС (владелец никогда не блокируется).
   - Классификация: `direct` (ЛС, временный игровой пропуск `game_dm` для участников активных групповых игр при `dm.enabled = 0`, активные догадки/безумие/Растяпа в чат-играх через `classify_group_game_trigger`, реплай, `@mention`, алиас), `spontaneous` (случайный шанс с отсевом коротких 1–2-словных междометий `< 14` симв. и `< 3` слов) или `context_ai` (Decision-1). До вызова LLM `try_send_fast_game_reply()` обрабатывает механические игровые вводы (`+`/`-` в лобби, текстовые голоса, `/мояроль`, `/шепот`, лаконичные ночные выборы), а `sync_poll_vote_to_games()` синхронизирует открытые Telegram-опросы в реальном времени.
2. **Квоты, скрытый `StyleCoach` и `PromptAssembler` (`prompt_assembler.py#L80-L410`):**
   - `assemble_chat_messages()` держит байт-стабильный `static_sys` + `stable_world_block` + шагающее окно диалога в начале и выносит всё изменчивое в финальный пользовательский хвост (`dyn_ctx`) с явным разделением спикеров и свободой живой формы. В `v11.0` (`prompt_assembler.py#L145-L165`) при реплае через ≥2 промежуточных сообщения параллельной беседы автоматически встраивается сниппет цели `[ответ на #rid от Автор: «...»]`, чтобы основная модель не путала ветки.
   - Доступ к режимам интеллектуального совета `style_consult` сохраняется при отключении голосового StyleCoach.
3. **Агентный цикл, Runtime Harness и протокол вклинивания `v11.2–v11.9` (`tg_client.py#L1409-L1480`, `#L4270-L4565`, `harness.py`):**
   - Бюджеты неприкосновенны: **`MAX_TOOL_STEPS = 50`**, **`MAX_TURN_WALL_SEC = 900.0`** (поднято в `v11.7` под тяжёлые видеомонтажи), `parallel_limit=6` (read-only параллельно, мутирующие последовательно), внешний таймаут `600.0` для `video_director`, `420.0` для `python_repl` и `150.0` для остальных инструментов.
   - `TurnLedger`, `BeforeToolRegistry`, неразрушающее сжатие `res#N` и grounding retry (`_detect_ungrounded_claim`).
   - **Протокол вклинивания Decision-1 (`_context_ai_check_missing`, `tg_client.py#L1401-L1446`, `v11.2`):** помимо `[SILENT]`, инлайн-реакций и выразительных тулов (`CONTEXT_EXPRESSIVE_TOOLS` + `CONTEXT_RECON_TOOLS`), самодостаточные пересланные посты каналов (`[переслано из канала ...`) и живые шутки/реплики на реальных ходах (`trigger_text != ""`) без непроверенных фактических догадок (`_CONTEXT_FACT_GUESS_RE`) проходят сразу с **1-го раунда** (устраняя 2× расход токенов и ложное сворачивание удачных шуток в `[SILENT]`); при срабатывании на фактической догадке подсказка просит перепроверить факт, не подталкивая к `[SILENT]`.
   - **Точность статусов запуска арта (`tool_domains/dispatch.py#L504-L508`, `v11.2`):** при планировании списка референсов `refs_planned` в `generate_art` отправитель исключается из `resolved_names` только если уже добавлен через `include_sender_avatar=True` — благодаря этому просьба «нарисуй меня» с `participant_names=[sender_name]` корректно отражает `[аватар <имя>]` вместо ложного «Рефов нет».
4. **Пост-обработка, `[SILENT]`, целостность текста, `#msg_id` и нативный HTML (`tg_client.py#L4612-L4860`, `burst_sender.py#L415-L545`):**
   - `[SILENT]` opt-out (`_is_silent_opt_out`, `_silent_twice`) проверяет `ToolExecutor.is_read_only_call` по записям `TurnLedger`: не подавляет отчёт после мутирующих тулов, корректно исполняет инлайн-реакции `[react:]` из `res_fix` и пропускает фоновую рефлексию `maybe_reflect_episode` при двойном `[SILENT]`.
   - `_text_integrity_issue()` (`tg_client.py#L1322-L1375`) отлавливает CJK/не-русскую кириллическую порчу токенов, но допускает осознанный перевод/ответ на казахском, японском, китайском или корейском, когда об этом просил собеседник.
   - 4-слойная проверка `#msg_id` (`extract_candidate_msg_ids`, `tg_client.py#L4968-L5095`): несуществующие/удалённые ID вычищаются из БД и рендерятся обычным текстом, а для каждого живого `#msg_id` собирается карта его **собственного** `thread_id` (`msg_thread_map`) из памяти окна, SQLite (`get_messages_by_ids`) и Telethon (`_extract_thread_id`).
   - **Нативные упоминания `tg://user?id=`, кросс-топиковые диплинки и `send_file_safe` (`burst_sender.py#L338-L362`, `#L458-L608`, `#L862-L1240`):** `[Имя](tg://user?id=123456)` преобразуется в `<a href="tg://user?id=123456">Имя</a>` и **сохраняется даже в строгих чатах с `allow_tg_links=False`**, тогда как `t.me`/`tg://join` ссылки вырезаются. В `render_telegram_html(..., msg_thread_map=...)` и `send_burst(..., msg_thread_map=...)` в `build_tg_msg_url` подставляется собственный `thread_id` цитируемого сообщения (или `0`, если топик неизвестен). В `send_file_safe()` (`burst_sender.py#L1069`) значение `reply_to=0` не перетирает `thread_id` форумного топика (`effective_reply_to = reply_to if reply_to else (thread_id or None)`), а в `send_album_safe()` (`burst_sender.py#L1182`) подписи усекаются до 1024 символов уже после HTML-экранирования.
5. **Отложенная доставка медиа (`slavik_bot/media_outbox.py`, `v11.9`) и безопасный жизненный цикл (`slavik_bot/main.py`, `scripts/restart_guard.py`):**
   - Готовый видеорендер, не успевший отправиться в свой ход (или поставленный в очередь оператором), записывается атомарно (`tmp` → `rename`) через `enqueue_media()` в `data/outbox/<id>.json`.
   - Фоновый тикер `run_outbox_ticker(bot)` каждые `OUTBOX_TICK_SEC = 30 с` вызывает `deliver_outbox_once(bot)`: сначала восстанавливает зависшие после рестарта `*.sending` файлы старше `OUTBOX_SENDING_STALE_SEC = 300 с` (`_recover_stale_sending`), валидирует JSON-объект и свежесть (`<= 24 ч`), проверяет `bot.authorized`, `chat.enabled` и `chat.allow_media`, и отправляет файл ровно тем же путём `ToolExecutor._sandbox_rpc("send_video", ...)` (preflight QA + Telegram preparation + `MediaEgressGate`).
   - Временные сбои (`retryable` / `TimeoutError` / `ConnectionError` / `OSError`) автоматически возвращают элемент в очередь до `OUTBOX_MAX_ATTEMPTS = 3`; итог переносится в `outbox/done/` или `outbox/failed/`.
   - В `slavik_bot/main.py#L31-L49` подкласс `_Server(uvicorn.Server)` перехватывает `SIGINT`/`SIGTERM` без повторного переброса сигнала, чтобы блок `finally` всегда выполнял `bot.stop()`, `llm.close()` и `db.close()`. Перед любым плановым рестартом сервиса на Kubik запускается `scripts/restart_guard.py --minutes 20`: в `v12.0` (`scripts/restart_guard.py#L34-L39`) `scan()` сбрасывает незакрытые записи `turns`, `arts` и `directors` от умершего процесса при встрече события `lifecycle` с фазой `starting` или `ready`, исключая ложные `ЗАНЯТО` после предыдущего рестарта и одновременно надёжно фиксируя живую работу, начатую после запуска.
   - В `slavik_bot/persona.py#L276` (`AUTONOMOUS_SKILLS_RULES`) добавлена умная маршрутизация видеомонтажа: простая фраза или диалог персонажа Тостера идёт напрямую в быстрый `toster_archive(action="mashup")` (~1 мин, с авто-QA спикеров), а эдиты под музыку, песни, Kimo, дубляж и точечные правки — в субагента `video_director`.

> [!WARNING]
> Тест `tests/test_v78_perf_and_timeouts.py` читает объединённые исходники хода через `read_source_set("turn")`. Он проверяет `parallel_limit=6`, таймауты Python и видеорежиссёра, общий бюджет и отсутствие метода `_match_skill_hint`.

---

## Связанные страницы
- [Чат-игры, ведущий и движок «Башня» (Секты и Фиалки)](./chat-games-and-clocktower.md)
- [Агентные инструменты (52), батчинг, StreamMoments и песочница](./tools-sandbox-and-skills.md)
- [LLM-шлюз, Decision-1, Vision, StyleCoach и голосовой контур](./llm-models-and-voice.md)
- [Квоты, тарифные планы, управление активностью и защита от флуда](./quotas-and-antiabuse.md)
- [Наблюдаемость, 6-фазный Waterfall, Экзамен 20/20, Shadow Bench (229) и ИИ-Оценщик](./observability-exams-and-ai-reviewer.md)
- [Технический долг, архитектурные риски и дорожная карта](../governance/tech-debt-risks-and-roadmap.md)

## Видимость контекста и проверка поручений

При сокращении истории в запросе указаны число оставшихся сообщений и ID для дочитывания. На прямом ходе с медиа в группе в контекст попадает указатель прежних обращений этого автора в той же теме. Выбор применимой договорённости и сворачивания подробностей остаётся за моделью. Личные остатки GPT Image и бюджет сообщений показаны отдельно. При сжатии трассы система сначала сокращает вывод, сохраняя аргументы для повторной проверки [инструментов](./tools-sandbox-and-skills.md).
