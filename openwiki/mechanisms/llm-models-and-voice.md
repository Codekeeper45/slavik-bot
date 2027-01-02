---
type: "Механизм"
title: "LLM-модели, голос, музыкальная студия и StyleCoach"
description: "Маршруты LLMClient (OpenCode Go, CliProxy, OpenRouter, custom/*, NanoGPT), приоритет opencode-go/muse-ember-1.1 для vision, дуэт GPT ↔ GLM с 18+ защитой StyleCoach, мультимодельная музыкальная студия NanoGPT + OpenRouter (Lyria 4, Lyria 3.5 image_to_music, ACE-Step, Yue2, MiniMax Cover/3 и лимит 3 песни/день), голосовой контур Fish/Gemini/STT/Shazam и прайсинг с TTFR-телеметрией."
tags:
  - llm
  - decision-1
  - vision
  - tts
  - stt
  - music-studio
  - nanogpt
  - persona
  - style-coach
  - video-director
  - pricing
  - safety
verified:
  - by: openwiki/0.9.0
    at: 2027-01-02T10:42:08.814Z
sources:
  - id: openwiki-source-49d7f243b2f8cc493553bb43
    resource: repo://scripts/pre_deploy_check.py
  - id: openwiki-source-73ed4738415567742ecde264
    resource: repo://slavik_bot/art_evidence.py
  - id: openwiki-source-45f8a4fb61c9aa93dc5b7d83
    resource: repo://slavik_bot/commands.py
  - id: openwiki-source-0d397c96fd7841323d21bfac
    resource: repo://slavik_bot/config.py
  - id: openwiki-source-c11bee1ab9dae3491ec1dfb7
    resource: repo://slavik_bot/db_schema.py
  - id: openwiki-source-87fcf91706835f3f4393ae2d
    resource: repo://slavik_bot/dm_bridge.py
  - id: openwiki-source-1064d04439b23cf047f17fd5
    resource: repo://slavik_bot/emotion_engine.py
  - id: openwiki-source-ff74a58a53d3af7ed07fe4aa
    resource: repo://slavik_bot/fish_voice.py
  - id: openwiki-source-f37d3e1735d871ff717d80f8
    resource: repo://slavik_bot/gemini_tts.py
  - id: openwiki-source-cfae25a978c2e119c6290357
    resource: repo://slavik_bot/llm_base.py
  - id: openwiki-source-e1ea0690d48544640a1c53a8
    resource: repo://slavik_bot/llm_chat.py
  - id: openwiki-source-ae7a1d3ab74f6854bb6cb5c3
    resource: repo://slavik_bot/llm_core.py
  - id: openwiki-source-f53ee152d09007072150e327
    resource: repo://slavik_bot/llm_decisions.py
  - id: openwiki-source-7c2f25df23fe6398142f3354
    resource: repo://slavik_bot/llm_embeddings.py
  - id: openwiki-source-ecb8082a81e0afec2f4f5586
    resource: repo://slavik_bot/llm_images.py
  - id: openwiki-source-3c91b4c5e8df0d3907db7106
    resource: repo://slavik_bot/llm_safety.py
  - id: openwiki-source-6713baa9cc1bab1cef630248
    resource: repo://slavik_bot/llm_speech.py
  - id: openwiki-source-200fa3800b61f379d7ce6422
    resource: repo://slavik_bot/llm_vision.py
  - id: openwiki-source-0b68bf9afe47fbec950a92df
    resource: repo://slavik_bot/llm.py
  - id: openwiki-source-efa2329396562043cf38f868
    resource: repo://slavik_bot/media_identify.py
  - id: openwiki-source-6be62e3509d3dc9e7167c3a2
    resource: repo://slavik_bot/music_studio.py
  - id: openwiki-source-fd9b8572eb6ca8cfff24fdd5
    resource: repo://slavik_bot/persona.py
  - id: openwiki-source-bce097d3435748dcfa62518b
    resource: repo://slavik_bot/pricing.py
  - id: openwiki-source-0cb03aa83b4f01cab24bb409
    resource: repo://slavik_bot/prompt_assembler.py
  - id: openwiki-source-f06a85792b1b4065435c6587
    resource: repo://slavik_bot/providers_health.py
  - id: openwiki-source-512de4c01c3489ab83e91663
    resource: repo://slavik_bot/quotas.py
  - id: openwiki-source-aff942a1f1a815aa6626d740
    resource: repo://slavik_bot/style_coach.py
  - id: openwiki-source-2634c28d2e6587b408b02aaa
    resource: repo://slavik_bot/tool_domains/dispatch.py
  - id: openwiki-source-d2fee580b7705edc07a28094
    resource: repo://slavik_bot/tools.py
  - id: openwiki-source-36a5b2ad03575cedd8ee0f08
    resource: repo://slavik_bot/turn_loop.py
  - id: openwiki-source-0efd4295fe2d3d21764eb093
    resource: repo://slavik_bot/turn_prompt.py
  - id: openwiki-source-d0f29927376f194a06f778a4
    resource: repo://slavik_bot/video_director.py
  - id: openwiki-source-7b8a0521bbaeb17f4b602b37
    resource: repo://tests/test_peak8.py
  - id: openwiki-source-fa5cf57af13032f516c18c2a
    resource: repo://tests/test_v400_wave2_dm_and_helium_fallback.py
generated: { by: "antigravity", at: "2027-01-02T10:42:08.814Z" }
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

## Как устроен клиент после v40.5 W3

Импорты остаются в `slavik_bot.llm`. Фасад собирает `LLMClient` и экспортирует общие имена из `llm_base.__all__`, включая приватные функции. Стрелка на схеме ведёт от класса к его базе.

```mermaid
flowchart TD
    C[LLMClient] --> I[LLMImages]
    C --> S[LLMSafety]
    C --> T[LLMSpeech]
    C --> E[LLMEmbeddings]
    I --> V[LLMVision]
    S --> V
    V --> A[LLMAudioIn]
    A --> H[LLMChat]
    H --> D[LLMDecisions]
    D --> K[LLMCore]
    T --> K
    E --> K
```

`LLMCore` создаёт HTTP-клиент и выбирает адрес провайдера. В `llm_chat.py` проверка IHKDEV вызывает Google Decisions. Если оценка фрагментов через Decisions не удалась, `score_chat_chunks` может передать пакет в `_score_batch_llm_fallback`, который вызывает `chat_complete`. Поэтому обе функции оценки находятся в слое чата.

Текущую паузу `_OPENCODE_429_UNTIL` слои читают и обновляют через фасад. Там же во время вызова берутся `emit_event`, `FALLBACK_REF_IMAGE_MODELS` и `FALLBACK_TEXT_IMAGE_MODELS`. Подмена этих имён в тестах действует и на уже созданный клиент.

`LLMSafety.check_image_safety` проверяет до четырёх кадров, исключает подпись и разделяет кэш по SHA-256 и режиму 18+. Когда проверки недоступны, метод возвращает `safe=False`. Генерация в `LLMImages` использует встроенный фильтр модели.

## Карта маршрутизации запросов

```mermaid
flowchart LR
    CALLER["Модули бота (tg_client, tools, memory, art_pipeline, style_coach, browser_agent)"] --> CLIENT["LLMClient (slavik_bot/llm.py)"]

    CLIENT -->|"prefix opencode-go/*"| OG["OpenCode Go (GLM 5.3 Flash, GLM 5.4, DeepSeek v4.1 Flash)"]
    CLIENT -->|"prefix openrouter/*"| OR["OpenRouter (meta/muse-ember-1.1:free, scaledown/classify-1, STT word_times)"]
    CLIENT -->|"prefix custom/*"| CUS["OpenAI-совместимый провайдер (URL + ключ из .env / SQLite)"]
    CLIENT -->|"gemini-* без выбранного провайдера"| GCHAT["Google GenAI"]
    CLIENT -->|"прочие модели"| CP["Local CliProxy (127.0.0.1:8317/v1)"]
    CLIENT -->|"decision_evaluate / score_chat_chunks / image safety"| S1["SystemOne (gemini-decision-1) + ScaleDown Classify-1 (NSFW/fallback)"]
    CLIENT -->|"embed_texts (768d)"| EMB["Google → OpenCode Go (gemini-embedding-2)"]

    CLIENT -->|"STT primary (Google keys)"| GG_STT["Google GenAI Direct STT (sem=2, escalating 429 cooldown)"]
    GG_STT -.->|"fallback (без bad_audio_models)"| CP_AUD["CliProxy input_audio (circuit-breaker 30м)"]
    CP_AUD -.->|"OpenRouter STT fallback"| OR_STT["OpenRouter word_times (fish transcribe-2-pro:free / elevenlabs/scribe-v2)"]

    CLIENT -->|"speakers"| CAST{"Все роли доступны?"}
    CAST -->|"Нет или несовместимы"| FAIL["Отказ с данными о составе"]
    CAST -->|"Fish, до четырёх запросов одновременно"| FISH
    CAST -->|"Два голоса Gemini"| GTTS
    CLIENT -->|"Один голос Fish"| FISH["Fish Audio s3-pro-free (48kHz Opus + 20 голосов ТостерСкрипт)"]
    FISH -.->|"auto-fallback"| FISH21["Fish Audio s2.1-pro-free"]
    CLIENT -->|"TTS gemini / fallback"| GTTS["GeminiTTSClient (30 голосов, ротация ключей)"]
    CLIENT -->|"TTS grok"| CP_TTS["CliProxy /audio/speech (grok-voice-tts-1.0)"]
    GTTS -.->|"резерв для одного голоса"| EDGE["edge-tts + ffmpeg libopus"]

    CLIENT -->|"каждый вызов"| METER["_dispatch_usage → model_usage_log"]
```

---

## Матрица моделей, провайдеров и подсистем

| Подсистема | Метод / модуль | Модель по умолчанию | Провайдер и эндпоинт | Цепочка отказоустойчивости |
| :--- | :--- | :--- | :--- | :--- |
| Основной чат и оркестрация тулов | `LLMClient.chat_complete()` | `Settings.default_chat_model` | OpenCode Go / CliProxy / `custom/*` | `FALLBACK_CHAT_MODELS` в рамках бюджета `CHAT_FALLBACK_BUDGET_SEC = 150s` |
| Стиль на входе и редактура | `generate_style_coach_hint`, `edit_draft` | `custom/deepseek-v4.1-flash-1017` | Модель коуча из настроек | Доступные резервы в пределах времени шага |
| Мультимодальный советник | `generate_multimodal_advisor_advice` | `custom/gemini-4-helium` | IHKDEV | Neon → Astra → резервы по типу входа |
| Автономный браузер-субагент | `run_browser_subagent()` (`browser_agent.py`) | `opencode-go/deepseek-v4.1-flash` (`browser_agent_model`) | OpenCode Go поверх Camofox (`127.0.0.1:9381`) | `allow_fallback=True`, авто-закрытие своих вкладок в `finally` |
| Видео | `video_describe` | `Settings.default_video_model` | Предел по умолчанию 12 МБ, звук включён | Контактный лист кадров и `vision_describe` |
| Видео-режиссёр (монтаж) | `run_video_director()` (`video_director.py`) | `gpt-6.2-sol` (`video_director_effort="medium"`) | Local CliProxy (`video_director_model` и `video_director_effort` в панели) | До 18 раундов в рамках бюджета с авто-QA глазами и ушами |
| Классификация | `decision_evaluate` | Зависит от задачи | Google, OpenCode Go, custom, ScaleDown | Бюджет и доступность определяют резерв |
| Семантические эмбеддинги | `embed_texts()` (`llm_embeddings.py`) | `gemini-embedding-2` (768d) | Google → OpenCode Go | Без подмены модели ради совместимости векторного индекса |
| Распознавание речи (STT) | `word_times()` / `hear_clip()` / `transcribe_audio()` (`llm_audio_in.py`) | Прямой Google GenAI (`Semaphore(2)`, эскалируемый 429-кулдаун) + OpenRouter STT | Google GenAI → CliProxy (`_audio_proxy_bad_models`) → OpenRouter (`fish-audio/transcribe-2-pro:free`, `elevenlabs/scribe-v2`) | Трёхуровневый каскад с биллингом через `_dispatch_usage` |
| Генерация и правка артов | `generate_image()` (`llm_images.py`) | `gpt-image-2.6` | CliProxy (`/images/edits`, `/images/generations`, `/chat/completions`) | По Ст. 6 Конституции действует встроенный фильтр самой модели |
| Синтез речи (TTS) | `synthesize_voice_ogg()` (`llm_speech.py`) | `fish` (`s3-pro-free`) | Fish Audio (20 верифицированных голосов ТостерСкрипт + многоголосие) | `Fish s3-pro-free → Fish s2.1-pro-free → GeminiTTSClient → edge-tts` |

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

- `LLMClient.configure_custom_provider(base_url, api_key, models)` (`slavik_bot/llm_core.py`) подключает любой OpenAI-совместимый эндпоинт (vLLM, Ollama, LM Studio, DeepSeek, OpenRouter и др.) из `.env` (`CUSTOM_LLM_*`) или live-настроек SQLite в веб-панели.
- Его модели появляются в каталоге панели с префиксом `custom/<имя>`, а ключ (`custom_llm_api_key`) хранится в SQLite и фильтруется из ответов панели через `SECRET_SETTINGS`.

---

## Голосовой контур: Fish Audio `s3-pro-free`, 20 голосов ТостерСкрипт и отказоустойчивый STT

- **STT (`word_times`, `hear_clip`, `transcribe_audio`, `llm_audio_in.py`):** прямой Google GenAI под `Semaphore(2)` с кэшем мёртвых пар `_gemini_dead_km` и эскалируемым 429-кулдауном (`120 → 360 → 1080 → 1800 с`) → резерв CliProxy `input_audio` (кэш `_audio_proxy_bad_models` и 30-мин circuit-breaker) → OpenRouter `word_times` (`fish-audio/transcribe-2-pro:free`, `elevenlabs/scribe-v2`).
- **Fish Audio `s3-pro-free` (`config.py#L53`, `fish_voice.py#L33-L122`, `llm_speech.py`):** 48 kHz Opus, 20 верифицированных голосов `TOSTERSCRIPT_FISH_VOICES`, блок-лист `UNVOICED_TOSTER_CHARACTERS` (`is_unvoiced_toster_character()`) против тихой подмены неозвученных персонажей и многоголосая склейка диалогов `speakers=[...]`.

---

### Многоголосый диалог в v41.2

Перед постановкой в очередь `send_voice` проверяет состав. Для Fish подходят ID, имена из списков ТостерСкрипт и `CURATED_FISH_VOICES`, а также результаты поиска каталога. У Gemini должны быть две совместимые роли. При неполном или смешанном составе ответ содержит `resolved_speakers`, `unresolved_speakers` и `max_gemini_speakers`. Ошибка многоголосого синтеза завершает попытку без одноголосой озвучки сценария.

В `llm_speech.py` до четырёх реплик Fish синтезируются одновременно. FFmpeg получает части в порядке сценария. Предел этого маршрута составляет 14 сегментов. Метаданные содержат число исходных, синтезированных и отсечённых сегментов (`total_lines`, `synthesized_lines`, `truncated_lines`). При постановке в очередь известны только исходное число и отсечение. У [монтажа в Python](./tools-sandbox-and-skills.md) отдельная граница в 24 строки.

---

## Мультимодельная музыкальная студия (NanoGPT + OpenRouter) и обновления v43

### Генерация, каверы, редакция и музыка по картинке (`slavik_bot/music_studio.py`, `config.py`, `web_ui.html`)
- `Settings` поддерживает `NANOGPT_API_KEY` и `NANOGPT_BASE_URL` (по умолчанию `https://api.nano-gpt.com/api/v1`), а `music_studio.offered(settings, chat)` активирует студию при наличии либо `nanogpt_api_key`, либо `openrouter_api_key` (если `allow_music=1`).
- **Шесть моделей NanoGPT в едином диспетчере `MusicStudio.call_nanogpt_music()`:**
  - `nanogpt/google/lyria-4` (`POST /api/v1/audio/speech`, `$0.11`) — флагманская генерация новых песен с нуля до 5 минут;
  - `nanogpt/google/lyria-3.5` (`POST /api/tts` с `image_url`, `$0.11`) — генерация саундтрека/песни по картинке (`ref_image_msg_id`, `ref_image_media_id`, `ref_image_url`, `ref_image_workspace_path`);
  - `nanogpt/ACE-Step-v1.5-XL-Turbo` (`POST /api/tts` -> `202` + опрос `GET /api/tts/status`, `~$0.005`) — быстрый и точный аудио-кавер (`cover`, в т.ч. треков с вокалом!), репейнт участка (`inpaint`/`repaint` через `repainting_start`/`repainting_end`), продление концовки (`extend`) и допись интро (`prepend`), с контролем `strength` (0..1), защитой `steps` в диапазоне `10..20` (обход ошибки сервера `TTS_INVALID_STEPS` при `steps < 10`), `bpm`, `key_scale`, `time_signature`, `vocal_language`, `lyrics` и `seed`;
  - `nanogpt/yue2-3b/music-to-music` (`POST /api/tts`, `$0.15`) — полная вокальная перепевка / кавер с новым или переведённым текстом (обязательно требует `lyrics` + `audio` + `style`);
  - `nanogpt/minimax/music-cover` (`POST /api/tts`, `$0.15`) — жанровый трансфер стиля с сохранением мелодии (`audio` + `text`);
  - `nanogpt/minimax/music-3` (`POST /api/tts`, `$0.15`) — альтернативная text-to-music генерация.
- **Эфемерный HTTPS-аплоадер и источники референсов:** для audio-to-audio / image-to-music моделей NanoGPT, требующих публичный HTTPS URL, `_upload_ephemeral_file()` загружает нормализованный локальный MP3/WAV (или картинку) на `tmpfile.link` с резервом на `tmpfiles.org` (а `.ogg`-треки предварительно перекодирует в MP3). `_prepare_instrumental_ref()` принимает сообщение из чата (`ref_message_id`), внешнюю ссылку (`ref_url` — YouTube/SoundCloud/TikTok/MP3 через `video_studio.download_external_media`), `ref_media_id`, `ref_workspace_path` или прошлый `track_id`/`ref_track_id`.
- **Авто-роутинг и квота 3 песни/день:** при `model='auto'` `execute_tool()` выбирает `lyria-3.5` при передаче картинки, настроенную модель (`lyria-4`) для `generate`, `ACE-Step-v1.5-XL-Turbo` для `cover` и NanoGPT-правок (`edit`, `style_reference`, `direct_arrange`), а OpenRouter `google/lyria-4` — для изоляции/замены отдельных стемов при наличии `thought_signature` и ключа OpenRouter (с автоматическим fallback на NanoGPT при `HTTP 402`). Базовый дневной лимит песен повышен до **3 песен/день на участника** во всех чатах и ЛС (`db_schema.py`, `quotas.py`, `dm_bridge.py`, `commands.py`, `web_ui.html`); каталог `MUSIC_MODELS` в веб-панели включает все 6 моделей NanoGPT.
- **Обучение агента:** скиллы `skills/lyria_music_studio.md` и `skills/songwriting_and_genres.md`, схема `TOOL_SCHEMA` (`generate_music`) и матрица в `persona.py` описывают выбор моделей, калибровку `strength`/`steps`, правила написания текстов в ритм кавера/пародии и цепочки правок через `send_to_chat=False`.

### Приоритет Vision, фоновый fallback, StyleCoach 18+, Shazam и прайсинг (`v43`)
- **Стабильный Vision-приоритет (`llm_base.py`):** `preferred_muse_vision_model()` ставит стабильный `opencode-go/muse-ember-1.1` перед нестабильным `custom/muse-ember-1.1` (последний остаётся первым резервом в `preferred_muse_vision_fallbacks()`).
- **Быстрый фоновый fallback (`llm_chat.py`):** в `custom_bg_fast_fb` первым идёт нестрогий рабочий `custom/deepseek-v4.1-flash-1214`, а уже за ним `custom/gpt-6-luna` и `custom/glm-5.3-flash`.
- **StyleCoach 18+ и очистка мотивов (`style_coach.py`):** в `pick_style_coach_model(..., allow_nsfw=True)` переключение на `IHKDEV_TEXT_CHAIN` выполняется только для строгих моделей (`gemini`, `helium`, `google/`, `claude`, `gpt-6-*`); быстрые нестрогие модели вроде `opencode-go/deepseek-v4.1-flash-fast` сохраняются без подмены. В `detect_overused_bot_motifs()` URL предварительно вырезаются (`_MOTIF_URL_RE`), чтобы `https` не помечался как повторяющийся мотив.
- **Закрытие HTTP-сессий Shazam (`media_identify.py`):** `identify_audio_track()` гарантированно закрывает `shazam.http_client` и вложенную aiohttp-сессию в блоке `finally`, устраняя утечки `Unclosed client session`.
- **Прайсинг и TTFR-телеметрия (`pricing.py`, `turn_epilogue.py`):** в `DEFAULT_MODEL_PRICING` добавлены тарифы `nanogpt/google/lyria-4`, `nanogpt/google/lyria-3.5`, `nanogpt/ACE-Step-v1.5-XL-Turbo`, `nanogpt/yue2-3b/music-to-music`, `nanogpt/minimax/music-cover`, `nanogpt/minimax/music-3`, `gpt-6.3-astra`, `gpt-image-2.6`, `gpt-image-2.6-flare`, `opencode-go/deepseek-v4.1-flash-fast`, `custom/gemini-4-helium`. Расширен `_HEAVY_LATENCY_TOOLS` (включая `generate_music`); `evaluate_turn_anomalies()` оценивает `slow_turn` по `ttfr_ms` (вынося медленный эпилог `>= 5 с` в отдельный флаг `slow_epilogue`) и не поднимает ложный `direct_silent_opt_out` на коротких репликах (`<= 10` символов) и дедупликации после ожидания очереди (`>= 5 с`).

## Связанные страницы
- [Глобальная архитектура и карта подсистем Slavik Bot](../architecture/system-map.md)
- [Жизненный цикл хода в Telegram](./telegram-turn-lifecycle.md)
- [Веб-панель управления и REST API](../reference/web-panel-and-api.md)
- [Визуальный контур: референсы, арты и безопасность медиа](./visual-refs-art-and-safety.md)
- [Конфигурация, деплой и тестовая база](../reference/config-deployment-and-tests.md)
