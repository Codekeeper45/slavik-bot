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
    at: 2026-12-31T05:30:07.315Z
sources:
  - id: openwiki-source-49d7f243b2f8cc493553bb43
    resource: repo://scripts/pre_deploy_check.py
  - id: openwiki-source-73ed4738415567742ecde264
    resource: repo://slavik_bot/art_evidence.py
  - id: openwiki-source-45f8a4fb61c9aa93dc5b7d83
    resource: repo://slavik_bot/commands.py
  - id: openwiki-source-0d397c96fd7841323d21bfac
    resource: repo://slavik_bot/config.py
  - id: openwiki-source-1064d04439b23cf047f17fd5
    resource: repo://slavik_bot/emotion_engine.py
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
  - id: openwiki-source-d0f29927376f194a06f778a4
    resource: repo://slavik_bot/video_director.py
  - id: openwiki-source-7b8a0521bbaeb17f4b602b37
    resource: repo://tests/test_peak8.py
  - id: openwiki-source-fa5cf57af13032f516c18c2a
    resource: repo://tests/test_v400_wave2_dm_and_helium_fallback.py
generated: { by: "codex", at: "2026-12-31T05:30:07.315Z" }
---

# Маршрутизация моделей и голос Славика

## Резервные модели для Helium в v40.0

Если выбран `custom/gemini-4-helium`, советник, StyleCoach и генератор концептов используют один порядок. У советника он одинаков для `world`, `intent`, `creative` и `theory`. На этапе Astra передаются и изображения, и аудио. В чате с `allow_nsfw=1` все три строгие модели IHKDEV исключаются.

```mermaid
flowchart LR
    H["Helium"] -->|ошибка или пауза| N["Neon"]
    N -->|ошибка или пауза| A["Astra на IHKDEV"]
    A -->|сбой| R["Остальные резервы подсистемы в пределах её бюджета"]
```

При HTTP 404 или `model_not_found` Helium и Neon пропускаются без сетевого запроса до 600 секунд. Свежий каталог IHKDEV с моделью снимает эту паузу досрочно. Отдельные сигналы недоступности и ограничения аккаунта продолжают действовать. Тесты Wave 2 проверяют порядок HTTP-запросов на локальном транспорте. Доступность реального провайдера они не измеряют.

Оценка эмоций использует `gemini-decision-2` с исключением ScaleDown и скрытием ответов в телеметрии. Бюджет составляет 4,2 секунды. На стыке с подготовкой ответа ожидание ограничено остатком бюджета и 0,5 секунды. При доступности CLIProxy для совместимых вопросов предусмотрен резерв `gpt-6-luna`.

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
| Стиль на входе и редактура | `generate_style_coach_hint`, `edit_draft` | `custom/deepseek-v4.1-flash-1017` | Модель коуча из настроек | Доступные резервы в пределах времени шага |
| Мультимодальный советник | `generate_multimodal_advisor_advice` | `custom/gemini-4-helium` | IHKDEV | Neon → Astra → резервы по типу входа |
| Автономный браузер-субагент | `run_browser_subagent()` (`browser_agent.py`) | `opencode-go/deepseek-v4.1-flash` (`browser_agent_model`) | OpenCode Go поверх Camofox (`127.0.0.1:9381`) | `allow_fallback=True`, авто-закрытие своих вкладок в `finally` |
| Видео | `video_describe` | `Settings.default_video_model` | Предел по умолчанию 12 МБ, звук включён | Контактный лист кадров и `vision_describe` |
| Видео-режиссёр (монтаж) | `run_video_director()` (`video_director.py`) | `gpt-6.2-sol` (`video_director_effort="medium"`) | Local CliProxy (`video_director_model` и `video_director_effort` в панели) | До 18 раундов в рамках бюджета с авто-QA глазами и ушами |
| Классификация | `decision_evaluate` | Зависит от задачи | Google, OpenCode Go, custom, ScaleDown | Бюджет и доступность определяют резерв |
| Семантические эмбеддинги | `embed_texts()` (`llm.py#L648`) | `opencode-go/gemini-embedding-2` (768d) | OpenCode Go Embeddings | Без подмены модели ради совместимости векторного индекса |
| Распознавание речи (STT) | `word_times()` / `hear_clip()` / `transcribe_audio()` (`llm.py#L2833-L3135`) | Прямой Google GenAI (`Semaphore(2)`, эскалируемый 429-кулдаун) + OpenRouter STT | Google GenAI → CliProxy (`_audio_proxy_bad_models`) → OpenRouter (`fish-audio/transcribe-2-pro:free`, `elevenlabs/scribe-v2`) | Трёхуровневый каскад с биллингом через `_dispatch_usage` |
| Генерация и правка артов | `generate_image()` (`llm.py#L3138`) | `gpt-image-2.6` | CliProxy (`/images/edits`, `/images/generations`, `/chat/completions`) | По Ст. 6 Конституции действует встроенный фильтр самой модели |
| Синтез речи (TTS) | `synthesize_voice_ogg()` (`llm.py#L3631`) | `fish` (`s3-pro-free`) | Fish Audio (20 верифицированных голосов ТостерСкрипт + многоголосие) | `Fish s3-pro-free → Fish s2.1-pro-free → GeminiTTSClient → edge-tts` |

---

## Дуэт GPT ↔ GLM и голос `@HuntYourMind+` (`slavik_bot/style_coach.py`, `persona.py`, `tg_client.py`)

```mermaid
flowchart TD
    IN["Сообщение в чате"] --> PRE["Настроенный StyleCoach"]
    IN --> S1["System 1 Recall + контекст"]
    PRE --> GPT["GPT-6.1 Terra (SLAVIK_DEEP_PROMPT + тулы)"]
    S1 --> GPT
    GPT -->|"style_consult"| SC["Коуч или мультимодальный советник"]
    SC --> GPT
    GPT -->|"Решение"| OUT["Текст, действие, ожидание или молчание"]
    GPT -->|"После инструментов"| POST["Редактура по настройке чата"]
    POST -->|"Исходник и предложение"| GPT
```

### Как разделена ответственность в дуэте
1. **Ядро характера (`SLAVIK_DEEP_PROMPT` в `slavik_bot/persona.py#L14-L50`):**
   - Сохраняет живую, острую и некабинетную манеру (без `!`, `...`, длинных тире ` — `, скобочек `))`, канцелярита и серий извинений) в пределах бюджета `static_sys ≤ 15 600` символов.
   - В п. 4 Славик сопоставляет версии с фактами и ищет противоречия перед ответом. Он может высказать догадку с конкретной зацепкой или спросить `style_consult`. Выбор принадлежит модели.
   - Контрольные суммы `SLAVIK_DEEP_PROMPT`, `SLAVIK_SELF_CORE` и `format_style_coach_post_tool_echo` закреплены в `tests/test_peak8.py#L20-L56`, при этом пользовательские промпты персон в БД не перезаписываются.
   - Общие правила `AUTONOMOUS_SKILLS_RULES` описывают инструменты, подготовку файлов и доступ к источникам.
2. **Pre-Turn режиссура (`generate_style_coach_hint()` в `slavik_bot/style_coach.py`):**
   - Работает параллельно с подготовкой хода. Ожидание ограничено, поздний результат доступен на следующем шаге.
   - Опирается на `FACT_FOCUS` и `CHAT_RHYTHM` (`style_coach.py#L62-L98`): короткий первый заход без преамбул и переименований («это не X, а Y»), смелые догадки по контексту, продолжение ролевой игры прямо из роли, и полная глубина, когда человек просит объяснить или выполнить поручение.
3. **Консультации через `style_consult`**
   - В режиме `style` используется `style_consult_model`. Для консультации на GLM 5.4 предусмотрено до 2200 токенов и низкое усилие рассуждения.
   - В режиме `theory` отдельная сессия получает цель, факты, черновик и недавние реплики. Промпт различает сведения участников и возможные версии.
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
