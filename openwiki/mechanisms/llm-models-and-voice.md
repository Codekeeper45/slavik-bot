---
type: "Механизм"
title: "Маршрутизация моделей и голос Славика"
description: "Маршруты LLMClient (вкл. произвольный OpenAI-совместимый провайдер custom/*), дуэт GPT ↔ GLM (@HuntYourMind+: GLM 5.3 Flash на входе и по запросу и GLM 5.4 style_consult), Decision-1 / ScaleDown Classify-1, Muse Ember видео-зрение и голосовой контур Fish/Gemini/STT."
tags:
  - llm
  - decision-1
  - vision
  - tts
  - stt
  - persona
  - style-coach
  - video-director
  - safety
verified:
  - by: openwiki/0.9.0
    at: 2026-12-24T08:51:57.445Z
sources:
  - id: openwiki-source-49d7f243b2f8cc493553bb43
    resource: repo://scripts/pre_deploy_check.py
  - id: openwiki-source-45f8a4fb61c9aa93dc5b7d83
    resource: repo://slavik_bot/commands.py
  - id: openwiki-source-0d397c96fd7841323d21bfac
    resource: repo://slavik_bot/config.py
  - id: openwiki-source-1064d04439b23cf047f17fd5
    resource: repo://slavik_bot/emotion_engine.py
  - id: openwiki-source-ff74a58a53d3af7ed07fe4aa
    resource: repo://slavik_bot/fish_voice.py
  - id: openwiki-source-f37d3e1735d871ff717d80f8
    resource: repo://slavik_bot/gemini_tts.py
  - id: openwiki-source-0b68bf9afe47fbec950a92df
    resource: repo://slavik_bot/llm.py
  - id: openwiki-source-fd9b8572eb6ca8cfff24fdd5
    resource: repo://slavik_bot/persona.py
  - id: openwiki-source-0cb03aa83b4f01cab24bb409
    resource: repo://slavik_bot/prompt_assembler.py
  - id: openwiki-source-f06a85792b1b4065435c6587
    resource: repo://slavik_bot/providers_health.py
  - id: openwiki-source-aff942a1f1a815aa6626d740
    resource: repo://slavik_bot/style_coach.py
  - id: openwiki-source-6073f7d77755812a5dc07983
    resource: repo://slavik_bot/tg_client.py
  - id: openwiki-source-2634c28d2e6587b408b02aaa
    resource: repo://slavik_bot/tool_domains/dispatch.py
  - id: openwiki-source-54414e005d339c899aa4935f
    resource: repo://slavik_bot/tool_domains/hypotheses.py
  - id: openwiki-source-d0f29927376f194a06f778a4
    resource: repo://slavik_bot/video_director.py
  - id: openwiki-source-7b8a0521bbaeb17f4b602b37
    resource: repo://tests/test_peak8.py
generated: { by: "codex", at: "2026-12-24T08:51:57.445Z" }
---

# Маршрутизация моделей и голос Славика

В v35 для оценки эмоций используется отдельный короткий маршрут gemini-decision-2 с резервом gpt-6-luna-decision без ScaleDown. Первой попытке выделяется до 950 мс, всему расчёту до 1550 мс. Ожидание на стыке с подготовкой ответа ограничено остатком бюджета и 400 мс. Сырые ответы классификатора исключены из события decision_api_call.

На v34.4 фоновый GLM 5.3 Flash при исключении может повторить запрос через второй настроенный маршрут. Совет приходит до первого ответа либо на продолжении после инструмента. Длительность генерации и факт передачи различаются.


Terra выбирает действия и окончательный ответ. GLM Flash предлагает подачу, GLM 5.4 помогает с творческой задачей или догадкой.

---

## Зачем нужен единый `LLMClient`

1. **Единая точка маршрутизации и отказоустойчивости:** скрывает различия провайдеров (`OpenCode Go`, `CliProxy`, `OpenRouter`, произвольный OpenAI-совместимый `custom/*`, `Google GenAI`, `Fish Audio`), таймауты, `reasoning_effort` и каскады fallback.
2. **Общий пул соединений и учёт расходов:** `LLMClient` держит `httpx.AsyncClient` и универсальный коллбэк `_usage_cb` (`set_usage_callback` / `_dispatch_usage`), записывающий вызовы чата, Decision-1, эмбеддингов, аудио, видео-зрения и артов в `model_usage_log`.
3. **Защита от капризов провайдеров:** нормализация `tool_calls`, спасение инлайн-вызовов `DSML` / XML-тулов вне блоков кода и повтор без `reasoning_effort`, если модель потратила лимит на скрытые рассуждения (`finish_reason == "length"`).

---

## Карта маршрутизации запросов

```mermaid
flowchart LR
    CALLER["Модули бота (tg_client, tools, memory, art_pipeline, style_coach, browser_agent)"] --> CLIENT["LLMClient (slavik_bot/llm.py)"]

    CLIENT -->|"prefix opencode-go/*"| OG["OpenCode Go (GLM 5.3 Flash, GLM 5.4, DeepSeek v4.1 Flash)"]
    CLIENT -->|"prefix openrouter/*"| OR["OpenRouter (meta/muse-ember-1.1:free, scaledown/classify-1, STT word_times)"]
    CLIENT -->|"prefix custom/*"| CUS["OpenAI-совместимый провайдер (URL + ключ из .env / SQLite)"]
    CLIENT -->|"прочие модели (gpt-*, gemini-*)"| CP["Local CliProxy (127.0.0.1:8317/v1)"]
    CLIENT -->|"decision_evaluate / score_chat_chunks / image safety"| S1["SystemOne (gemini-decision-1) + ScaleDown Classify-1 (NSFW/fallback)"]
    CLIENT -->|"embed_texts (768d)"| EMB["OpenCode Go Embeddings (gemini-embedding-2)"]

    CLIENT -->|"STT primary (Google keys)"| GG_STT["Google GenAI Direct STT (sem=2, escalating 429 cooldown)"]
    GG_STT -.->|"fallback (без bad_audio_models)"| CP_AUD["CliProxy input_audio (circuit-breaker 30м)"]
    CP_AUD -.->|"OpenRouter STT fallback"| OR_STT["OpenRouter word_times (fish transcribe-2-pro:free / elevenlabs/scribe-v2)"]

    CLIENT -->|"TTS primary (fish + multi-voice)"| FISH["Fish Audio s3-pro-free (48kHz Opus + 20 голосов ТостерСкрипт)"]
    FISH -.->|"auto-fallback"| FISH21["Fish Audio s2.1-pro-free"]
    CLIENT -->|"TTS gemini / fallback"| GTTS["GeminiTTSClient (30 голосов, ротация ключей)"]
    CLIENT -->|"TTS grok"| CP_TTS["CliProxy /audio/speech (grok-voice-tts-1.0)"]
    GTTS -.->|"последний резерв"| EDGE["edge-tts + ffmpeg libopus"]

    CLIENT -->|"каждый вызов"| METER["_dispatch_usage → model_usage_log"]
```

---

## Матрица моделей, провайдеров и подсистем

| Подсистема | Метод / модуль | Модель по умолчанию | Провайдер и эндпоинт | Цепочка отказоустойчивости |
| :--- | :--- | :--- | :--- | :--- |
| Основной чат и оркестрация тулов | `LLMClient.chat_complete()` | `opencode-go/deepseek-v4.1-flash` (в проде на Kubik: `gpt-6.1-terra`) | OpenCode Go / CliProxy / `custom/*` | `FALLBACK_CHAT_MODELS` в рамках бюджета `CHAT_FALLBACK_BUDGET_SEC = 150s` |
| Стиль на входе и по запросу | `generate_style_coach_hint()` / `generate_post_tool_style_pass()` (`style_coach.py`) | `opencode-go/glm-5.3-flash` (`reasoning_effort="none"`) | OpenCode Go (режимы `full` / `consult_only`, отдельный флаг `style_post_tool_enabled`) | Строго fail-open: при таймауте/сбое ход продолжается без задержки |
| Советник догадок (`style_consult`) | `ToolDispatchMixin` (`dispatch.py#L65-L120`) | `opencode-go/glm-5.4` (`reasoning_effort="low"`, `max_tokens=2200`) | OpenCode Go (настройка `style_consult_model`) | Автоматический фоллбэк на `style_coach_model` (`glm-5.3-flash`) |
| Автономный браузер-субагент | `run_browser_subagent()` (`browser_agent.py`) | `opencode-go/deepseek-v4.1-flash` (`browser_agent_model`) | OpenCode Go поверх Camofox (`127.0.0.1:9381`) | `allow_fallback=True`, авто-закрытие своих вкладок в `finally` |
| Нативное видео-зрение и OCR | `video_describe()` (`llm.py#L2001`) | `openrouter/meta/muse-ember-1.1:free` (`Settings.default_video_model`) | OpenRouter (`video_model` настраивается в панели) + параллельный STT | При ошибке `:free` → `openrouter/meta/muse-ember` → 8-кадровый контакт-лист + `vision_describe()` |
| Видео-режиссёр (монтаж) | `run_video_director()` (`video_director.py`) | `gpt-6.2-sol` (`video_director_effort="medium"`) | Local CliProxy (`video_director_model` и `video_director_effort` в панели) | До 18 раундов в рамках бюджета с авто-QA глазами и ушами |
| Быстрый классификатор / скоринг | `decision_evaluate()` / `score_chat_chunks()` (`llm.py#L791`, `#L1071`) | `gemini-decision-1` + `openrouter/scaledown/classify-1` | OpenCode Go SystemOne / OpenRouter Decisions (для NSFW и цензурных фоллбэков) | При `429` пробует `gpt-6-luna-decision` / `scaledown/classify-1`, затем `180s` cooldown |
| Семантические эмбеддинги | `embed_texts()` (`llm.py#L648`) | `opencode-go/gemini-embedding-2` (768d) | OpenCode Go Embeddings | Без подмены модели ради совместимости векторного индекса |
| Распознавание речи (STT) | `word_times()` / `hear_clip()` / `transcribe_audio()` (`llm.py#L2833-L3135`) | Прямой Google GenAI (`Semaphore(2)`, эскалируемый 429-кулдаун) + OpenRouter STT | Google GenAI → CliProxy (`_audio_proxy_bad_models`) → OpenRouter (`fish-audio/transcribe-2-pro:free`, `elevenlabs/scribe-v2`) | Трёхуровневый каскад с биллингом через `_dispatch_usage` |
| Генерация и правка артов | `generate_image()` (`llm.py#L3138`) | `gpt-image-2.6` | CliProxy (`/images/edits`, `/images/generations`, `/chat/completions`) | По Ст. 6 Конституции действует встроенный фильтр самой модели |
| Синтез речи (TTS) | `synthesize_voice_ogg()` (`llm.py#L3631`) | `fish` (`s3-pro-free`) | Fish Audio (20 верифицированных голосов ТостерСкрипт + многоголосие) | `Fish s3-pro-free → Fish s2.1-pro-free → GeminiTTSClient → edge-tts` |

---

## Дуэт GPT ↔ GLM и голос `@HuntYourMind+` (`slavik_bot/style_coach.py`, `persona.py`, `tg_client.py`)

```mermaid
flowchart TD
    IN["Сообщение в чате"] --> PRE["Pre-Turn: GLM 5.3 Flash (reasoning=none, ожидание совета до 8 с на первом шаге)"]
    IN --> S1["System 1 Recall + контекст"]
    PRE --> GPT["GPT-6.1 Terra (SLAVIK_DEEP_PROMPT + тулы)"]
    S1 --> GPT
    GPT -->|"style_consult, режим style или theory"| SC["style_consult → GLM 5.4 (reasoning=low)"]
    SC --> GPT
    GPT -->|"Решение"| OUT["Текст, действие, ожидание или молчание"]
    GPT -->|"После инструментов"| POST["Редактура GLM 5.3 Flash"]
    POST -->|"Исходник и предложение"| GPT
```

### Как разделена ответственность в дуэте
1. **Ядро характера (`SLAVIK_DEEP_PROMPT` в `slavik_bot/persona.py#L14-L50`):**
   - Сохраняет живую, острую и некабинетную манеру (без `!`, `...`, длинных тире ` — `, скобочек `))`, канцелярита и серий извинений) в пределах бюджета `static_sys ≤ 15 600` символов.
   - В п. 4 Славик сопоставляет версии с фактами и ищет противоречия перед ответом. Он может высказать догадку с конкретной зацепкой или спросить `style_consult`. Выбор принадлежит модели.
   - Контрольные суммы `SLAVIK_DEEP_PROMPT`, `SLAVIK_SELF_CORE` и `format_style_coach_post_tool_echo` закреплены в `tests/test_peak8.py#L20-L56`, при этом пользовательские промпты персон в БД не перезаписываются.
   - В общей инструкции `AUTONOMOUS_SKILLS_RULES` есть подсказки по [связям реплик](./memory-3-and-graph.md), сравнению групп и проверке исключений. Модель сама выбирает источники и формулирует ставку по итогам проверки.
2. **Pre-Turn режиссура (`generate_style_coach_hint()` в `slavik_bot/style_coach.py`):**
   - Работает параллельно с подготовкой хода на `opencode-go/glm-5.3-flash` (`reasoning_effort="none"`, `max_tokens=700`) в режиме `style_coach_mode="full"` (или отключается в `consult_only`).
   - Опирается на `FACT_FOCUS` и `CHAT_RHYTHM` (`style_coach.py#L62-L98`): короткий первый заход без преамбул и переименований («это не X, а Y»), смелые догадки по контексту, продолжение ролевой игры прямо из роли, и полная глубина, когда человек просит объяснить или выполнить поручение.
3. **Советник догадок `style_consult` (`dispatch.py#L65-L120`):**
   - Роутится на `style_consult_model` (по умолчанию `opencode-go/glm-5.4`, `reasoning_effort="low"`, `max_tokens=2200`, `timeout=22s`) с автоматическим фоллбэком на `style_coach_model`.
   - В режиме `style` коуч получает диалог и помогает с подтекстом и подачей. Для `mode="theory"` Славик передаёт только задачу `goal`, наблюдения `facts` и при желании черновик `draft`. Советник сначала проверяет, что следует из наблюдений. Для оставшихся пробелов предлагает версии и способы проверки в отдельной сессии без инструментов. Его мнение само по себе не подтверждает факт. История чата автоматически не добавляется. Модель сама выбирает вызов и проверяет вывод. Сокращение полей помечается. Оба режима учитывают включение коуча и выбор модели.
4. **Редактура после инструментов.** Предложение коуча может вернуться основной модели для повторной формулировки. Система проверяет сохранность ответа. Для отдельного совета Terra может вызвать `style_consult` с goal, facts или draft.
5. **Диагностика владельца `/слречь` (`slavik_bot/commands.py#L1649-L1672`):**
   - Показывает статус коуча (`включён` / `по запросу` / `выключен`), модель стиля (`style_coach_model` с учётом по-чатового override), доступность редактуры (`style_post_tool_enabled`), градус (`soft`/`balanced`/`sharp`/`spicy`) и модель советника `style_consult` (`style_consult_model`).

---

## Произвольный OpenAI-совместимый провайдер (`custom/*`)

- `LLMClient.configure_custom_provider(base_url, api_key, models)` (`slavik_bot/llm.py#L477`) подключает любой OpenAI-совместимый эндпоинт (vLLM, Ollama, LM Studio, DeepSeek, OpenRouter и др.) из `.env` (`CUSTOM_LLM_*`) или live-настроек SQLite в веб-панели.
- Его модели появляются в каталоге панели с префиксом `custom/<имя>`, а ключ (`custom_llm_api_key`) хранится в SQLite и фильтруется из ответов панели через `SECRET_SETTINGS`.

---

## Голосовой контур: Fish Audio `s3-pro-free`, 20 голосов ТостерСкрипт и отказоустойчивый STT

- **STT (`word_times`, `hear_clip`, `transcribe_audio`, `llm.py#L2833-L3135`):** прямой Google GenAI под `Semaphore(2)` с кэшем мёртвых пар `_gemini_dead_km` и эскалируемым 429-кулдауном (`120 → 360 → 1080 → 1800 с`) → резерв CliProxy `input_audio` (кэш `_audio_proxy_bad_models` и 30-мин circuit-breaker) → OpenRouter `word_times` (`fish-audio/transcribe-2-pro:free`, `elevenlabs/scribe-v2`).
- **Fish Audio `s3-pro-free` (`config.py#L53`, `fish_voice.py#L33-L122`, `llm.py#L3631`):** 48 kHz Opus, 20 верифицированных голосов `TOSTERSCRIPT_FISH_VOICES`, блок-лист `UNVOICED_TOSTER_CHARACTERS` (`is_unvoiced_toster_character()`) против тихой подмены неозвученных персонажей и многоголосая склейка диалогов `speakers=[...]`.

---

## Связанные страницы
- [Глобальная архитектура и карта подсистем Slavik Bot](../architecture/system-map.md)
- [Жизненный цикл хода в Telegram](./telegram-turn-lifecycle.md)
- [Веб-панель управления и REST API](../reference/web-panel-and-api.md)
- [Визуальный контур: референсы, арты и безопасность медиа](./visual-refs-art-and-safety.md)
- [Конфигурация, деплой и тестовая база](../reference/config-deployment-and-tests.md)
