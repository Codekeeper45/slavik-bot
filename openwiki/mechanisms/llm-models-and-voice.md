---
type: "Механизм"
title: "LLM-шлюз, Decision-1, Vision и голосовой контур"
description: "Как единый LLMClient маршрутизирует чат-модели, Decision-1, эмбеддинги, Vision, STT/TTS (Fish Audio, Gemini TTS, Grok, Edge) и управляет персонами, KV-кэшем и NSFW-фильтрами."
tags:
  - llm
  - decision-1
  - vision
  - tts
  - stt
  - persona
  - safety
verified:
  - by: openwiki/0.9.0
    at: 2026-12-03T15:16:21.767Z
sources:
  - id: openwiki-source-ff74a58a53d3af7ed07fe4aa
    resource: repo://slavik_bot/fish_voice.py
  - id: openwiki-source-f37d3e1735d871ff717d80f8
    resource: repo://slavik_bot/gemini_tts.py
  - id: openwiki-source-0b68bf9afe47fbec950a92df
    resource: repo://slavik_bot/llm.py
  - id: openwiki-source-fd9b8572eb6ca8cfff24fdd5
    resource: repo://slavik_bot/persona.py
generated: { by: "antigravity", at: "2026-12-03T15:16:21.767Z" }
---

# LLM-шлюз, Decision-1, Vision и голосовой контур

> **Аналогия:** `LLMClient` — это диспетчерский узел электростанции. Всем остальным модулям бота не нужно знать, какой генератор сейчас работает: OpenCode Go в облаке, локальный `CliProxy` на порту `8317`, ротация ключей Google GenAI или облако Fish Audio. Модули просто говорят: «ответь в чат», «оцени 40 чанков истории», «проверь картинку на NSFW» или «озвучь голосом диктора», — а диспетчер сам выбирает маршрут, держит бюджет времени, переключается на резерв и отчитывается по токенам в телеметрию.

---

## Зачем нужен единый `LLMClient`

1. **Единая точка маршрутизации и отказоустойчивости:** без общего шлюза каждый модуль (`tg_client.py`, `tools.py`, `memory.py`, `art_pipeline.py`) дублировал бы обработку HTTP-кодов, таймаутов, `reasoning_effort` и каскадов fallback.
2. **Общий пул соединений и учёт расходов:** `LLMClient` держит один `httpx.AsyncClient(timeout=120s, connect=15s)` и универсальный callback `_usage_cb` (`set_usage_callback` / `_dispatch_usage`), через который каждый успешный и ошибочный вызов чата, Decision-1, эмбеддингов и генерации картинок автоматически попадает в `model_usage_log` (см. [Наблюдаемость, экзамены и ИИ-оценщик](./observability-exams-and-ai-reviewer.md)).
3. **Защита от капризов провайдеров:** нормализация `tool_calls` (`normalize_tool_calls`), спасение инлайн-вызовов `DSML` / `<tool_call>` (`salvage_inline_tool_calls`) без ложных срабатываний внутри Markdown-кода, а также автоматический повтор без `reasoning_effort`, если модель потратила весь лимит на размышления (`finish_reason == "length"`).

---

## Карта маршрутизации запросов

```mermaid
flowchart LR
    CALLER["Модули бота (tg_client, tools, memory, art_pipeline)"] --> CLIENT["LLMClient (slavik_bot/llm.py)"]

    CLIENT -->|"prefix opencode-go/*"| OG["OpenCode Go (zen/go/v1)"]
    CLIENT -->|"прочие модели (gpt-*, gemini-*)"| CP["Local CliProxy (127.0.0.1:8317/v1)"]
    CLIENT -->|"decision_evaluate / score_chat_chunks / image safety"| S1["OpenCode Go SystemOne (/systemone)"]
    CLIENT -->|"embed_texts (768d)"| EMB["OpenCode Go Embeddings (/openai/v1/embeddings)"]

    CLIENT -->|"STT primary (Google keys)"| GG_STT["Google GenAI Direct STT (ротация ключей + is_stt_refusal)"]
    GG_STT -.->|"fallback (если нет 403/503 cooldown)"| CP_AUD["CliProxy input_audio (circuit-breaker 30м)"]

    CLIENT -->|"TTS primary (fish)"| FISH["Fish Audio s2.1-pro-free (48kHz Opus)"]
    CLIENT -->|"TTS gemini / 2 спикера / fallback"| GTTS["GeminiTTSClient (30 голосов, ротация ключей)"]
    CLIENT -->|"TTS grok"| CP_TTS["CliProxy /audio/speech (grok-voice-tts-1.0)"]
    GTTS -.->|"последний резерв"| EDGE["edge-tts + ffmpeg libopus"]

    CLIENT -->|"каждый вызов"| METER["_dispatch_usage → model_usage_log"]
```

---

## Матрица моделей, провайдеров и подсистем

| Подсистема | Метод `LLMClient` / модуль | Модель по умолчанию (`Settings`) | Провайдер и эндпоинт | Цепочка отказоустойчивости |
| :--- | :--- | :--- | :--- | :--- |
| Основной чат и тул-луп | `chat_complete()` | `opencode-go/deepseek-v4.1-flash` (живой override на Kubik: `gpt-6.1-terra`) | OpenCode Go (`OPENCODE_GO_BASE_URL`) или CliProxy (`CLIPROXY_BASE_URL`) | `FALLBACK_CHAT_MODELS` (7 моделей, первым CliProxy `gpt-6.1-terra`), общий бюджет `CHAT_FALLBACK_BUDGET_SEC = 150s` |
| Вспомогательные задачи (саммари, память, Vision) | `chat_complete()` / `vision_describe()` | `opencode-go/deepseek-v4.1-flash` | OpenCode Go / CliProxy | Для Vision: `vision_model -> default_aux_model -> default_chat_model -> FALLBACK_VISION_MODELS` (первым `gpt-6.1-terra`) |
| Быстрый классификатор и скоринг чанков | `decision_evaluate()` / `score_chat_chunks()` | `gemini-decision-1` | OpenCode Go SystemOne (`SYSTEMONE_BASE_URL/systemone`) | `gpt-6-luna-decision` (для текстовых задач); в `score_chat_chunks` — fallback на LLM JSON-ранжировщик `_score_batch_llm_fallback` |
| Модерация изображений (fail-closed) | `check_image_safety()` | `gemini-decision-1` (мультимодальный) | SystemOne (`allow_fallback=False`) + 10-мин cooldown при `429` | При `429` OpenCode Go мгновенно пропускает `opencode-go/*` → CliProxy Vision (`gpt-6.1-terra → gpt-6-luna → gpt-6.2-sol`) → прямой Google GenAI (`_vision_gemini_direct`) → при полном отказе **жёсткий блок** (`safe=False`) |
| Семантические эмбеддинги | `embed_texts()` | `opencode-go/gemini-embedding-2` (768d) | OpenCode Go (`EMBEDDINGS_BASE_URL/embeddings`) | Без подмены модели (чтобы не сломать совместимость векторного индекса) |
| Распознавание голосовых (STT) | `transcribe_audio()` | `gemini-3.8-flash` (прямой пул `gemini-3-flash-preview → 3.8 → 2.0`) | Приоритетно прямой Google GenAI Direct STT (`GOOGLE_GENAI_API_KEYS`) + проверка `is_stt_refusal()` | Резерв CliProxy `input_audio` с 30-мин circuit-breaker (`_audio_proxy_cooldown_until`) на 403/503 |
| Генерация и правка изображений | `generate_image()` | `gpt-image-2.6` | CliProxy (`/chat/completions` для Gemini с рефами, `/images/edits`, `/images/generations`) | При падении `/images/edits` описывает рефы через Vision и идёт в каскад `gpt-image-2.6 -> gpt-image-2 -> gpt-image-1.5` |
| Синтез речи (TTS) | `synthesize_voice_ogg()` | `fish` (`s2.1-pro-free`, голос `Дерзкий Парень`) | Fish Audio (`api.fish.audio/v1/tts`) | `Fish -> GeminiTTSClient (4 модели × до 5 ключей) -> edge-tts` (или `Grok -> Gemini -> edge-tts`) |

---

## Как работают ключевые механизмы внутри `llm.py`

### 1. Разрешение эндпоинта и стабильный KV-кэш OpenCode Go
- `_resolve_endpoint(model_spec, session_key)` (`slavik_bot/llm.py:418-429`) проверяет префикс `opencode-go/` и наличие `OPENCODE_GO_API_KEY`. Если оба условия выполнены — запрос идёт в OpenCode Go со снятым префиксом и заголовком `x-opencode-session`.
- `_opencode_headers(session_key)` вычисляет детерминированный `ses_slavik_<sha256[:16]>` из `session_key` (например, идентификатор чата). В сочетании с неизменным префиксом системного промпта из `build_static_system_prompt()` это позволяет попадать в prompt-кэш OpenCode Go.
- Извлечение кэшированных и рассуждающих токенов унифицировано для разных форматов провайдеров в `extract_cached_tokens_opt()` и `extract_reasoning_tokens()` (`slavik_bot/llm.py:147-193`), что питает метрики кэш-хита и стоимости.

### 2. Каскад `chat_complete()` и защита от сбоев провайдеров
- **Ограничение бюджета fallback:** `CHAT_FALLBACK_BUDGET_SEC = 150.0` не даёт цепочке из 6 моделей бесконечно держать блокировку чата.
- **Управление `reasoning_effort`:** модели OpenCode Go по умолчанию держат thinking включённым, поэтому `"off"`/`"none"` явно передаётся как `"reasoning_effort": "none"`. Если провайдер отвечает `HTTP 400` с жалобой на неизвестный параметр, параметр автоматически снимается и запрос повторяется на той же модели.
- **Спасение от пустого ответа при `finish_reason == "length"`:** если модель сожгла весь `max_tokens` на скрытые рассуждения, `chat_complete()` делает **один** повтор на той же модели с `reasoning_effort="none"`, чтобы сохранить KV-кэш, прежде чем уходить на fallback.
- **Спасение инлайн-вызовов инструментов (`salvage_inline_tool_calls`):** если прокси не распарсил `tool_calls`, а модель выплюнула сырые блоки `<|DSML|invoke ...>` или `<tool_call>{...}</tool_call>`, функция аккуратно извлекает их, но **игнорирует** любые совпадения внутри Markdown-кода (`_code_spans`) и пояснительной прозы.
- **Телеметрия переключений:** каждый переход по резерву пишет событие `llm_fallback` через `emit_event(...)`.

### 3. SystemOne (`gemini-decision-1`) и умный скоринг чанков
- `decision_evaluate()` обращается к `https://opencode.ai/inference/go/systemone/v1/systemone` и получает вероятности `noul` (`0.0..1.0`) сразу по словарю вопросов `questions` за один проход. При сбое `gemini-decision-1` и `allow_fallback=True` переключается на `gpt-6-luna-decision`.
- `score_chat_chunks()` делит чанки истории на батчи (до `batch_size=10` или `42 000` символов) и оценивает их параллельно через `asyncio.gather`. Если SystemOne отказывает (например, HTTP 400 на острой/NSFW-лексике), батч автоматически уходит в `_score_batch_llm_fallback()` (`aux_model -> default_chat_model`), чтобы не срывать поиск по чату.

### 4. Vision и двухуровневая защита безопасности (`check_image_safety` и фильтры)
- **Слой 1 (мгновенные текстовые/доменные фильтры):**
  - `is_hard_banned_web_query_or_url()` — **универсальные красные линии**, действующие **даже в 18+/NSFW-чатах** (CSAM/несовершеннолетние, неконсенсуальное насилие, жесть/суицид, экстремизм/нацизм, тяжёлые наркотики).
  - `is_nsfw_prompt()` и `is_unsafe_web_query_or_url()` — SFW-блоклист для обычных чатов; при этом `_NEGATED_SAFE_RE` вырезает фразы с отрицанием («без nsfw», «strictly no nudity»), чтобы не ловить ложные срабатывания на собственных безопасных суффиксах.
  - `is_policy_refusal()` отличает upstream-отказы безопасности от обычных ошибок сети.
- **Слой 2 (мультимодальный классификатор `check_image_safety` — строго fail-closed):**
  1. Намеренно игнорирует `context_hint` (`del context_hint`) — защита от prompt-injection через подписи пользователей.
  2. Для анимированных GIF/WebP `_extract_safety_frames()` выбирает до **4 равномерно распределённых кадров**, перекрывая обход «невинный первый кадр».
  3. Хранит решающие вердикты в SHA-256 LRU-кэше (`_img_safety_cache`, до 512 записей, с учётом флага `allow_nsfw`), но **не кэширует** `safety_check_unavailable`.
  4. Первичный проход: `gemini-decision-1` с `allow_fallback=False` (нельзя падать на текстовый `gpt-6-luna-decision`), проверяет 3 категории в 18+-чатах (`gore_violence`, `hate_extremism` с порогом `>= 0.55`, `shock_illegal`) и 4 категории в SFW-чатах (+ `nsfw_sexual`, порог `0.35`). При ответе `429` / `GoUsageLimitError` выставляется 10-минутный cooldown `_opencode_429_until`, чтобы следующие проверки сразу обходили лимит OpenCode Go.
  5. Резерв (v9.5): `backup_cands` включает `*FALLBACK_VISION_MODELS` (при `opencode_rate_limited` все `opencode-go/*` мгновенно пропускаются и первой идёт CliProxy-модель `gpt-6.1-terra`, затем `gpt-6-luna`, `gpt-6.2-sol`), а 3-м эшелоном при активных ключах выступает прямой Google GenAI Vision (`_vision_gemini_direct`); если все 3 эшелона отказали — возвращает `safe=False` (`fail_closed`).

---

## Голосовой контур: STT, Fish Audio и Gemini TTS

### Распознавание речи (STT)
`transcribe_audio()` (`slavik_bot/llm.py:1446-1525`) при наличии `GOOGLE_GENAI_API_KEYS` и дефолтной/Gemini STT-модели **сразу** идёт в прямой `_transcribe_gemini_direct()` (ротация ключей по `gemini-3-flash-preview → gemini-3.8-flash → gemini-2.0-flash` + учёт в `_dispatch_usage(subsystem="audio")`). Ответы проверяются валидатором `is_stt_refusal()` (`llm.py:103-112`), отбрасывающим пустые отписки модели вроде *«пожалуйста, прикрепите аудиофайл»* до записи в `messages.media_desc`. Резервный контур CliProxy `input_audio` защищён 30-минутным circuit-breaker (`_audio_proxy_cooldown_until`) при ответах `403`/`503`.

### Синтез речи (TTS) и умный роутинг провайдеров

```mermaid
flowchart TD
    IN["synthesize_voice_ogg(text, provider, voice, style, pace, speakers)"] --> ROUTE{"Умный роутинг провайдера"}
    ROUTE -->|"speakers (2 голоса) + Gemini доступен"| GEM["GeminiTTSClient"]
    ROUTE -->|"voice = hex ID (24-40) + Fish ключ"| FISH["Fish Audio s2.1-pro-free"]
    ROUTE -->|"voice начинается с ru-/kk-/uk-/en-"| EDGE["edge-tts"]
    ROUTE -->|"voice из 30 имён Gemini"| GEM
    ROUTE -->|"по умолчанию (prov=fish)"| FISH

    FISH -->|"48kHz OggS напрямую"| OUT["OGG/Opus байты в Telegram"]
    FISH -.->|"ошибка"| GEM_FB["Единый Gemini TTS fallback"]
    GEM -->|"PCM 24kHz -> ffmpeg libopus"| OUT
    GEM -.->|"ошибка / SafetyBlockedError"| EDGE
    GEM_FB -->|"успех"| OUT
    GEM_FB -.->|"ошибка"| EDGE
    EDGE -->|"MP3 -> ffmpeg libopus 36k"| OUT
```

- **Fish Audio (`slavik_bot/fish_voice.py` + `llm.py:1612-1752`):**
  - Основной провайдер (`s2.1-pro-free`), отдаёт готовый `OggS` Opus `48 kHz` без перекодирования.
  - `_prepare_fish_s21_text()` переводит русские теги в квадратных скобках (`[смеётся] -> [laugh]`, `[поёт] -> [singing]`, `[шёпотом] -> [whisper]` и т.д.), аккуратно выставляет `prosody.speed` (`0.90` / `1.10`), использует строгие границы слов против ложных срабатываний и обрезает незакрытый `[tag` на границе `1400` символов.
  - `FishVoiceCatalog` ищет голоса в `/model` с LRU-кэшем (256 записей, TTL 180с), автоматическим расширением поиска с `ru` на глобальный каталог при `< 3` хитах и защитой от кэширования пустых результатов при сбое сети.
- **Gemini TTS (`slavik_bot/gemini_tts.py`):**
  - Каталог из **30 официальных голосов** (`Puck`, `Fenrir`, `Charon`, `Kore`, `Leda` и др.) с русским семантическим поиском `resolve_gemini_voice()` / `search_gemini_voices()`.
  - `build_gemini_tts_parts()` собирает структурированный промпт (`# AUDIO PROFILE`, `## THE SCENE`, `### DIRECTOR'S NOTES`, `#### TRANSCRIPT`), преобразует звуковые теги в нативные (`<laugh>`, `<sigh>`, `<short pause>`) и режет длинную речь на чанки до 350 символов (**Anti-Decay chunking**), чтобы модель не теряла заданную эмоцию.
  - Поддерживает **диалоги на 2 спикера** (`multiSpeakerVoiceConfig`).
  - `GeminiTTSClient` крутит пул ключей Google GenAI по каскаду из 4 моделей (`gemini-3.8-flash-tts`, `gemini-3.8-flash-lite-tts`, `gemini-3.1-flash-tts-preview`, `gemini-2.5-flash-preview-tts`). Кулдауны разделены: `bad_key` блокирует ключ на 1 час (`_bad_key_until`), `quota/429` — только пару `(key_idx, model)` на 60 секунд, а `SafetyBlockedError` немедленно прекращает ретраи по ключам. Перекодирование PCM `24 kHz -> OGG/Opus 48 kHz` через `ffmpeg` вынесено за пределы сетевого цикла.

---

## Персоны и двухслойная сборка промпта (`slavik_bot/persona.py`)

Почему промпт разделён на **две отдельные функции**:
1. **`build_static_system_prompt(persona, chat, stickers)`** (`persona.py:219-249`) — **байт-в-байт стабильный префикс** для конкретного чата. Включает характер персоны (6 встроенных пресетов в `DEFAULT_PERSONAS`), правила глубокого фактчекинга первоисточников в спорах, естественного диалогового ритма без «режима техподдержки», матрицу инструментов `AUTONOMOUS_SKILLS_RULES` (включая `chat_analytics` и активное агентное управление памятью `remember`/`memory_change`), правила цитат `QUOTE_STYLE_RULES`, защиту от prompt-injection `UNTRUSTED_DATA_RULES`, заметку чата, блок `allow_nsfw` и до 12 стикеров. Именно его стабильность обеспечивает высокий prompt cache hit в OpenCode Go.
2. **`build_dynamic_context_block(...)`** (`persona.py:297-512`) — **изменчивый контекст хода**, который подставляется в пользовательскую часть запроса (не ломая кэш `system`). Содержит: текущее время (`UTC+5`), метаданные чата и собеседника (с жёстким правилом звать владельца **Owner**, никогда «владелец»), квоты отправителя, сжатую память, пульс дня, лор, мемы, медиа-сейф, топики форума, активные арт-задачи, живой статус песочницы `[СРЕДА КОНТЕЙНЕРА]`, последние ответы бота (`recent_bot_turns`), цепочки инструментов (`recent_actions`) и состояние активной игры.
3. **`format_relationship_vector(respect, trust, friction)`** (`persona.py:248-277`) переводит числовые оценки отношений из памяти в компактные человеческие метки тона.

---

## Связи с другими подсистемами и последствия изменений

| Связанная страница | Характер связи | Что сломается при неосторожном изменении |
| :--- | :--- | :--- |
| [Жизненный цикл хода в Telegram](./telegram-turn-lifecycle.md) | Вызывает `chat_complete()`, `transcribe_audio()`, `build_static_system_prompt()` и `build_dynamic_context_block()`. | Изменение формата возврата `chat_complete()` (`raw_message`, `tool_calls`, `cached_tokens_opt`) нарушит тул-луп и расчёт кэш-хита. |
| [Визуальный контур, референсы, арт и модерация](./visual-refs-art-and-safety.md) | Опирается на `generate_image()`, `vision_describe()`, `check_image_safety()` и текстовые фильтры `is_*`. | Ослабление fail-closed логики в `check_image_safety()` или удаление `_NEGATED_SAFE_RE` откроет обходы NSFW либо сломает SFW-генерацию. |
| [Наблюдаемость, экзамены и ИИ-оценщик](./observability-exams-and-ai-reviewer.md) | Получает все события `decision_api_call`, `llm_fallback`, `decision_image_safety` и записи `_dispatch_usage`. | Пропуск `_dispatch_usage()` исказит графики стоимости и расхода токенов; смена модели в `embed_texts()` потребует переиндексации `vec_index`. |
| [Конфигурация, деплой и тесты](../reference/config-deployment-and-tests.md) | Задаёт ключи и дефолтные модели через `Settings` и проверяет контракты промптов/безопасности тестами. | Изменение сигнатур публичных методов `LLMClient` проверяется статическим AST-тестом `test_h1_static_ast_signatures`. |
| [Глобальная архитектура и карта подсистем](../architecture/system-map.md) | Позиционирует `LLMClient` как единый шлюз ко всем внешним ИИ-провайдерам. | — |

---

## Подтверждённые факты, наблюдения и рекомендации

### Подтверждённые факты (из исходного кода)
- Все 6 пресетов в `DEFAULT_PERSONAS` привязаны к `tts_provider="fish"` с конкретными кураторскими hex-ID из `CURATED_FISH_VOICES`.
- `embed_texts()` жёстко ориентирован на `gemini-embedding-2` (768d) на `EMBEDDINGS_BASE_URL` и отчитывается в `_dispatch_usage(subsystem="embeddings")`.
- В `check_image_safety()` намеренно запрещён fallback SystemOne на `gpt-6-luna-decision` (`allow_fallback=False`), поскольку резервная модель текстовая; вместо этого используется отдельный Vision-резерв с итоговым `fail_closed`.

### Наблюдения и техдолг
- В `SLAVIK_CHILL_PROMPT` (`slavik_bot/persona.py:59`) в примере разговорных слов сохранились `чел`, `рил` и `бро`, хотя основной `SLAVIK_DEEP_PROMPT` (`persona.py:31`) прямо запрещает именно эти слова. Это осознанно для альтернативной персоны или наследие старой ревизии — требует решения владельца, если персона «Чилл» активно используется.
- `synthesize_voice_ogg()` пока не вызывает `_dispatch_usage()` для Fish Audio / Gemini TTS, тогда как прямой STT (`_transcribe_gemini_direct()`) уже отчитывается в `_dispatch_usage(subsystem="audio")`.

### Рекомендации
- При смене списка дефолтных моделей обновляй одновременно `config.py`, `FALLBACK_CHAT_MODELS` / `FALLBACK_VISION_MODELS` в `llm.py` и прайс-лист `pricing.py`, чтобы графики стоимости оставались точными.
- При добавлении новых правил в системный промпт всегда проверяй, попадают ли они в статическую (`build_static_system_prompt`) или динамическую (`build_dynamic_context_block`) часть, чтобы не обнулять KV-кэш OpenCode Go.
