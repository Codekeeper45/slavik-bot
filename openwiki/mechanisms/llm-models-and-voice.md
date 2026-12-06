---
type: "Механизм"
title: "LLM-шлюз, Decision-1, Vision, StyleCoach и голосовой контур"
description: "Уровень 3: как LLMClient маршрутизирует чат-модели, Decision-1, эмбеддинги, Vision, STT/TTS (Fish Audio s2.1-pro-free, Gemini TTS, Grok, Edge), StyleCoach (style_coach.py) и двухслойную сборку промптов persona.py."
tags:
  - llm
  - decision-1
  - vision
  - tts
  - stt
  - persona
  - style-coach
  - safety
verified:
  - by: openwiki/0.9.0
    at: 2026-12-04T08:26:56.603Z
sources:
  - id: openwiki-source-ff74a58a53d3af7ed07fe4aa
    resource: repo://slavik_bot/fish_voice.py
  - id: openwiki-source-f37d3e1735d871ff717d80f8
    resource: repo://slavik_bot/gemini_tts.py
  - id: openwiki-source-0b68bf9afe47fbec950a92df
    resource: repo://slavik_bot/llm.py
  - id: openwiki-source-fd9b8572eb6ca8cfff24fdd5
    resource: repo://slavik_bot/persona.py
  - id: openwiki-source-aff942a1f1a815aa6626d740
    resource: repo://slavik_bot/style_coach.py
generated: { by: "antigravity", at: "2026-12-04T08:26:56.603Z" }
---

# LLM-шлюз, Decision-1, Vision, StyleCoach и голосовой контур

> **Аналогия:** `LLMClient` — это диспетчерский узел электростанции. Модулям бота не нужно знать, какой генератор сейчас работает: OpenCode Go в облаке, локальный `CliProxy` на порту `8317`, ротация ключей Google GenAI или облако Fish Audio. Модули вызывают единый интерфейс («ответь в чат», «оцени чанки истории», «распознай голосовое», «озвучь реплику»), а диспетчер держит бюджет времени, переключается на резерв и отчитывается по токенам в телеметрию.

---

## Зачем нужен единый `LLMClient`

1. **Единая точка маршрутизации и отказоустойчивости:** скрывает различия провайдеров, таймауты, `reasoning_effort` и каскады fallback.
2. **Общий пул соединений и учёт расходов:** `LLMClient` держит `httpx.AsyncClient` и универсальный коллбэк `_usage_cb` (`set_usage_callback` / `_dispatch_usage`), через который вызовы чата, Decision-1, эмбеддингов, аудио и генерации картинок попадают в `model_usage_log` (см. [Наблюдаемость, 6-фазный Waterfall, Экзамен 20/20, Shadow Bench (229) и ИИ-Оценщик](./observability-exams-and-ai-reviewer.md)).
3. **Защита от капризов провайдеров:** нормализация `tool_calls`, спасение инлайн-вызовов `DSML` / XML-тулов вне блоков кода, а также повтор без `reasoning_effort`, если модель потратила лимит на скрытые рассуждения (`finish_reason == "length"`).

---

## Карта маршрутизации запросов

```mermaid
flowchart LR
    CALLER["Модули бота (tg_client, tools, memory, art_pipeline, style_coach)"] --> CLIENT["LLMClient (slavik_bot/llm.py)"]

    CLIENT -->|"prefix opencode-go/*"| OG["OpenCode Go (zen/go/v1)"]
    CLIENT -->|"прочие модели (gpt-*, gemini-*)"| CP["Local CliProxy (127.0.0.1:8317/v1)"]
    CLIENT -->|"decision_evaluate / score_chat_chunks / image safety"| S1["OpenCode Go SystemOne (/systemone)"]
    CLIENT -->|"embed_texts (768d)"| EMB["OpenCode Go Embeddings (/openai/v1/embeddings)"]

    CLIENT -->|"STT primary (Google keys)"| GG_STT["Google GenAI Direct STT (ротация ключей + is_stt_refusal)"]
    GG_STT -.->|"fallback (при отсутствии 403/503 cooldown)"| CP_AUD["CliProxy input_audio (circuit-breaker 30м)"]

    CLIENT -->|"TTS primary (fish)"| FISH["Fish Audio s2.1-pro-free (48kHz Opus)"]
    CLIENT -->|"TTS gemini / 2 спикера / fallback"| GTTS["GeminiTTSClient (30 голосов, ротация ключей)"]
    CLIENT -->|"TTS grok"| CP_TTS["CliProxy /audio/speech (grok-voice-tts-1.0)"]
    GTTS -.->|"последний резерв"| EDGE["edge-tts + ffmpeg libopus"]

    CLIENT -->|"каждый вызов"| METER["_dispatch_usage → model_usage_log"]
```

---

## Матрица моделей, провайдеров и подсистем

| Подсистема | Метод / модуль | Модель по умолчанию | Провайдер и эндпоинт | Цепочка отказоустойчивости |
| :--- | :--- | :--- | :--- | :--- |
| Основной чат и тул-луп | `LLMClient.chat_complete()` (`llm.py#L905`) | `opencode-go/deepseek-v4.1-flash` (живой override на Kubik: `gpt-6.1-terra`) | OpenCode Go (`OPENCODE_GO_BASE_URL`) или CliProxy (`CLIPROXY_BASE_URL`) | `FALLBACK_CHAT_MODELS` в рамках бюджета `CHAT_FALLBACK_BUDGET_SEC = 150s` |
| Вспомогательные задачи и Vision | `chat_complete()` / `vision_describe()` | `opencode-go/deepseek-v4.1-flash` | OpenCode Go / CliProxy | Для Vision: `vision_model → default_aux_model → default_chat_model → FALLBACK_VISION_MODELS` |
| Режиссёр стиля (`StyleCoach`) | `generate_style_coach_hint()` (`style_coach.py#L205`) | `opencode-go/glm-5.3-flash` (`DEFAULT_STYLE_COACH_MODEL`) | OpenCode Go / CliProxy (fail-open, таймаут 12с) | При сбое/таймауте возвращает `ok=False`, не задерживая основной ход; управляется глобальным тумблером Owner |
| Быстрый классификатор и скоринг чанков | `decision_evaluate()` / `score_chat_chunks()` (`llm.py#L585`, `#L755`) | `gemini-decision-1` | OpenCode Go SystemOne | `gpt-6-luna-decision` (для текста); в `score_chat_chunks` — fallback на LLM JSON-ранжировщик `_score_batch_llm_fallback` |
| Модерация веб/песочница-медиа (fail-closed) | `check_image_safety()` (`llm.py#L1255`) | `gemini-decision-1` (мультимодальный) | SystemOne (`allow_fallback=False`) + 10-мин cooldown при `429` | При `429` OpenCode Go пропускает `opencode-go/*` → CliProxy Vision (`gpt-6.1-terra` и резервы) → прямой Google GenAI Vision → при полном отказе `safe=False` (`fail_closed`) |
| Семантические эмбеддинги | `embed_texts()` (`llm.py#L539`) | `opencode-go/gemini-embedding-2` (768d) | OpenCode Go Embeddings | Без подмены модели ради совместимости векторного индекса |
| Распознавание речи (STT) | `transcribe_audio()` (`llm.py#L1691`) | Прямой Google GenAI (`gemini-3-flash-preview → 3.8 → 2.0`) | Ротация `GOOGLE_GENAI_API_KEYS` + фильтр `is_stt_refusal()` (`llm.py#L187`) | Резерв CliProxy `input_audio` с 30-мин circuit-breaker; `StreamMoments` также передаёт `audio_model` в `transcribe_audio` |
| Генерация и правка изображений | `generate_image()` (`llm.py#L1759`) | `gpt-image-2.6` | CliProxy (`/chat/completions` для Gemini с рефами, `/images/edits`, `/images/generations`) | По Ст. 6 Конституции действует встроенный фильтр самой модели-генератора (локальные арт-фильтры не добавляются; ошибки модели возвращаются честно) |
| Синтез речи (TTS) | `synthesize_voice_ogg()` (`llm.py#L2041`) | `fish` (`s2.1-pro-free`) | Fish Audio (`api.fish.audio/v1/tts`) | `Fish → GeminiTTSClient (4 модели × до 5 ключей) → edge-tts` (или `Grok → Gemini → edge-tts`) |

---

## Ключевые механизмы `llm.py` и `style_coach.py`

### 1. Разрешение эндпоинта и KV-кэш OpenCode Go
- `_resolve_endpoint(model_spec, session_key)` (`slavik_bot/llm.py#L526-L537`) направляет модели с префиксом `opencode-go/` в OpenCode Go с детерминированным заголовком `x-opencode-session: ses_slavik_<sha256[:16]>` (`#L515-L524`), а остальные — в локальный `CliProxy`.
- Вместе со стабильным префиксом `build_static_system_prompt()` это обеспечивает высокий prompt cache hit.

### 2. Каскад `chat_complete()` и защита от сбоев
- Бюджет `CHAT_FALLBACK_BUDGET_SEC = 150.0` (`llm.py#L94`) ограничивает суммарное время перебора резервных моделей.
- Если модель потратила лимит на рассуждения (`finish_reason == "length"`), `chat_complete()` повторяет запрос один раз на той же модели с `reasoning_effort="none"`.
- Инлайн-вызовы инструментов (`DSML` / `<tool_call>`) спасаются только вне Markdown-кода.

### 3. SystemOne (`gemini-decision-1`) и скоринг чанков
- `decision_evaluate()` (`llm.py#L585-L754`) оценивает словарь бинарных вопросов `noul` за один запрос; при сбое может падать на `gpt-6-luna-decision`.
- `score_chat_chunks()` (`llm.py#L755-L860`) параллельно оценивает батчи истории и при отказе SystemOne переключается на не-Google LLM JSON-ранжировщик.

### 4. Скрытый режиссёр стиля `StyleCoach` (`slavik_bot/style_coach.py`)
- Работает в двух режимах: скрытый пред-бриф перед ходом (если включён глобально настройкой `style_coach_enabled == "1"`) и явный инструмент `style_consult` (виден модели **только** когда `style_coach_enabled == "1"`, причём запрашиваемый `intensity` ограничен сверху глобальным `style_coach_intensity` Owner).
- `_compact_recent_dialogue()` (`style_coach.py#L78`) сохраняет метку `Owner (с аккаунта Славика)` без подмены на `Owner`, чтобы режиссёр стиля отличал ручные реплики владельца с аккаунта бота.
- Выполняется строго fail-open: при таймауте или сетевой ошибке возвращает `ok=False`, не ломая основной ответ.

### 5. Политика безопасности изображений и Ст. 6 Конституции
- **Для генерации артов (`ArtPipeline` / `generate_art`):** согласно Статье 6 Конституции (`AGENTS.md`), локальные текстовые и визуальные NSFW-фильтры сняты — решение принимает встроенный фильтр самой модели генерации, а ошибки модели честно передаются пользователю.
- **Для входящих/веб/песочница-медиа (`MediaEgressGate` → `check_image_safety()`):** сохраняется fail-closed классификатор (`llm.py#L1255-L1520`), который игнорирует пользовательский `context_hint`, проверяет до 4 кадров анимированных GIF/WebP, кэширует вердикты по SHA-256 с учётом `allow_nsfw` и применяет красные линии (CSAM/жесть/экстремизм) даже в 18+ чатах.

---

## Голосовой контур: STT, Fish Audio и Gemini TTS

- **STT (`transcribe_audio()`, `llm.py#L1691`):** при наличии `GOOGLE_GENAI_API_KEYS` идёт напрямую в Google GenAI с ротацией ключей, фильтрацией отказов через `is_stt_refusal()` (`llm.py#L187`) и учётом в `_dispatch_usage(subsystem="audio")`. Резерв — CliProxy `input_audio` с 30-минутным circuit-breaker.
- **TTS (`synthesize_voice_ogg()`, `llm.py#L2041`):** приоритезирует `Fish Audio s2.1-pro-free` (готовый `OggS` 48 kHz Opus, перевод русских тегов `[смеётся]` → `[laugh]`, `[поёт]` → `[singing]`), затем `GeminiTTSClient` (30 голосов, Anti-Decay chunking до 350 симв., диалоги на 2 спикера) и резервный `edge-tts`.

---

## Персоны и двухслойная сборка промпта (`slavik_bot/persona.py`)

1. **`build_static_system_prompt(persona, chat, stickers)` (`persona.py#L227-L280`):** байт-стабильный системный префикс (6 пресетов `DEFAULT_PERSONAS` привязаны к голосам Fish Audio, матрица 52 инструментов `AUTONOMOUS_SKILLS_RULES` включая `chat_info` и `style_consult`, правила цитат `QUOTE_STYLE_RULES`, защита `UNTRUSTED_DATA_RULES`, до 12 стикеров). Жёсткий бюджет в тестах: `≤ 18 500` символов (факт `v10.3`: `18 043`).
2. **`build_dynamic_context_block(...)` (`persona.py#L329-L656`):** изменчивый per-turn блок (время `UTC+5`, метаданные чата/собеседника, квоты, память, лор, медиа-сейф, топики, активные арты, `[СРЕДА КОНТЕЙНЕРА]`, последние действия и активная игра).

---

## Связанные страницы
- [Жизненный цикл хода в Telegram, контекст и антибан-доставка](./telegram-turn-lifecycle.md)
- [Визуальный контур: RefEngine, арты, TurnAlbum, Visual QA и безопасность медиа](./visual-refs-art-and-safety.md)
- [Наблюдаемость, 6-фазный Waterfall, Экзамен 20/20, Shadow Bench (229) и ИИ-Оценщик](./observability-exams-and-ai-reviewer.md)
- [Конфигурация, деплой, CLI-утилиты и тестовая база](../reference/config-deployment-and-tests.md)
