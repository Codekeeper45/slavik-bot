---
type: "Механизм"
title: "LLM-шлюз, роутинг моделей, Decision-1 и голос"
description: "Уровень 3: маршрутизация LLMClient (OpenCode Go, CliProxy, OpenRouter), субагент video_director (gpt-6.2-sol), Decision-1, Vision, видео-зрение stealth/tinsel-alpha + прямой gemini-2.5-flash STT с кэшем 404-ключей и таймкодами, Fish Audio s3-pro-free с кастом ТостерСкрипт и многоголосием (v11.7.1)."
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
    at: 2026-12-07T17:30:42.010Z
sources:
  - id: openwiki-source-0d397c96fd7841323d21bfac
    resource: repo://slavik_bot/config.py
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
  - id: openwiki-source-d0f29927376f194a06f778a4
    resource: repo://slavik_bot/video_director.py
generated: { by: "antigravity", at: "2026-12-07T17:30:42.010Z" }
---

# LLM-шлюз, Decision-1, Vision, StyleCoach и голосовой контур

> **Аналогия:** `LLMClient` — это диспетчерский узел электростанции. Модулям бота не нужно знать, какой генератор сейчас работает: OpenCode Go в облаке, локальный `CliProxy` на порту `8317`, ротация ключей Google GenAI или облако Fish Audio. Модули вызывают единый интерфейс («ответь в чат», «оцени чанки истории», «распознай голосовое», «озвучь реплику»), а диспетчер держит бюджет времени, переключается на резерв и отчитывается по токенам в телеметрию.

---

## Зачем нужен единый `LLMClient`

1. **Единая точка маршрутизации и отказоустойчивости:** скрывает различия провайдеров, таймауты, `reasoning_effort` и каскады fallback.
2. **Общий пул соединений и учёт расходов:** `LLMClient` держит `httpx.AsyncClient` и универсальный коллбэк `_usage_cb` (`set_usage_callback` / `_dispatch_usage`), через который вызовы чата, Decision-1, эмбеддингов, аудио, видео-зрения и генерации картинок попадают в `model_usage_log` (см. [Наблюдаемость, 6-фазный Waterfall, Экзамен 20/20, Shadow Bench (229) и ИИ-Оценщик](./observability-exams-and-ai-reviewer.md)).
3. **Защита от капризов провайдеров:** нормализация `tool_calls`, спасение инлайн-вызовов `DSML` / XML-тулов вне блоков кода, а также повтор без `reasoning_effort`, если модель потратила лимит на скрытые рассуждения (`finish_reason == "length"`).

---

## Карта маршрутизации запросов

```mermaid
flowchart LR
    CALLER["Модули бота (tg_client, tools, memory, art_pipeline, style_coach)"] --> CLIENT["LLMClient (slavik_bot/llm.py)"]

    CLIENT -->|"prefix opencode-go/*"| OG["OpenCode Go (zen/go/v1)"]
    CLIENT -->|"prefix openrouter/* (video_describe)"| OR["OpenRouter (stealth/tinsel-alpha, max_tokens=64000)"]
    CLIENT -->|"прочие модели (gpt-*, gemini-*)"| CP["Local CliProxy (127.0.0.1:8317/v1)"]
    CLIENT -->|"decision_evaluate / score_chat_chunks / image safety"| S1["OpenCode Go SystemOne (/systemone)"]
    CLIENT -->|"embed_texts (768d)"| EMB["OpenCode Go Embeddings (/openai/v1/embeddings)"]

    CLIENT -->|"STT primary (Google keys)"| GG_STT["Google GenAI Direct STT (gemini-2.5-flash / 2.5-flash-lite + таймкоды)"]
    GG_STT -.->|"fallback (при отсутствии 403/503 cooldown)"| CP_AUD["CliProxy input_audio (circuit-breaker 30м)"]

    CLIENT -->|"TTS primary (fish + multi-voice)"| FISH["Fish Audio s3-pro-free (48kHz Opus + каст ТостерСкрипт)"]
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
| Основной чат и тул-луп | `LLMClient.chat_complete()` (`llm.py#L905`) | `opencode-go/deepseek-v4.1-flash` (живой override на Kubik: `gpt-6.1-terra`) | OpenCode Go (`OPENCODE_GO_BASE_URL`) или CliProxy (`CLIPROXY_BASE_URL`) | `FALLBACK_CHAT_MODELS` в рамках бюджета `CHAT_FALLBACK_BUDGET_SEC = 150s` |
| Вспомогательные задачи и Vision | `chat_complete()` / `vision_describe()` | `opencode-go/deepseek-v4.1-flash` | OpenCode Go / CliProxy / Google GenAI (`gemini-2.5-flash` → `2.5-flash-lite` → `3-flash-preview`, с кэшем `_gemini_dead_km` для 404 «new users» ключей) | Для Vision: `vision_model → default_aux_model → default_chat_model → FALLBACK_VISION_MODELS` |
| Субагент-режиссёр монтажа (`v11.7`) | `run_video_director()` (`video_director.py#L150-L360`) | `gpt-6.2-sol` (`Settings.default_video_director_model` в `config.py#L64`, `effort="medium"`) | Local CliProxy (`video_director_model` live-редактируется в веб-панели) | Автономный цикл до 18 раундов (`DIRECTOR_WALL_BUDGET_SEC=540s`, внешний лимит в `tg_client.py` `600s`) + обязательный QA-гейт глазами и ушами (`inspect_video`) перед `send_video` |
| Нативное видео-зрение (`v11.4–v11.6`) | `video_describe()` (`llm.py#L1425-L1660`) | `openrouter/stealth/tinsel-alpha` (`$0/$0` в `pricing.py`) | OpenRouter (`OPENROUTER_BASE_URL`, `video_url` base64 MP4/MOV, `max_tokens=64000`) + параллельный STT с таймкодами (`timestamps=True`, `timeout=25s`) | Авто-конвертация WebM/MKV/крупных клипов в компактный MP4 (`<=12 МБ`) через `_prepare_video_for_tinsel()` (аудио-файлы без `vcodec` пропускают видео-подготовку без ошибки `rc=234`); при ошибке OpenRouter — автоматический fallback на 8-кадровый контакт-лист с таймкодами + `vision_describe()` |
| Режиссёр стиля (`StyleCoach`) | `generate_style_coach_hint()` (`style_coach.py#L255`) | `opencode-go/glm-5.3-flash` (`DEFAULT_STYLE_COACH_MODEL`, не подменяется) | OpenCode Go / CliProxy (fail-open, транспортный `timeout=12s` в `llm.chat_complete`) | При сбое/таймауте возвращает `ok=False`, не задерживая основной ход; управляется глобальным тумблером Owner |
| Быстрый классификатор и скоринг чанков | `decision_evaluate()` / `score_chat_chunks()` (`llm.py#L585`, `#L755`) | `gemini-decision-1` | OpenCode Go SystemOne | `gpt-6-luna-decision` (для текста); в `score_chat_chunks` — fallback на LLM JSON-ранжировщик `_score_batch_llm_fallback` |
| Модерация веб/песочница-медиа (fail-closed) | `check_image_safety()` (`llm.py#L1255`) | `gemini-decision-1` (мультимодальный) | SystemOne (`allow_fallback=False`) + 10-мин cooldown при `429` | При `429` OpenCode Go пропускает `opencode-go/*` → CliProxy Vision (`gpt-6.1-terra` и резервы) → прямой Google GenAI Vision → при полном отказе `safe=False` (`fail_closed`) |
| Семантические эмбеддинги | `embed_texts()` (`llm.py#L539`) | `opencode-go/gemini-embedding-2` (768d) | OpenCode Go Embeddings | Без подмены модели ради совместимости векторного индекса |
| Распознавание речи (STT, `v11.6–v11.7`) | `transcribe_audio()` (`llm.py#L2078-L2230`) | Прямой Google GenAI (`gemini-2.5-flash → gemini-2.5-flash-lite → gemini-3-flash-preview`) | Ротация `GOOGLE_GENAI_API_KEYS` с кэшированием мёртвых пар `_gemini_dead_km` при `HTTP 404 ("new users")` + режим `timestamps=True` (`[MM:SS]` + спикеры) + фильтр `is_stt_refusal()` (`llm.py#L187`) | Резерв CliProxy `input_audio` с 30-мин circuit-breaker; удалена выведенная из эксплуатации `gemini-2.0-flash` (404) |
| Генерация и правка изображений | `generate_image()` (`llm.py#L2217`) | `gpt-image-2.6` | CliProxy (`/chat/completions` для Gemini с рефами, `/images/edits`, `/images/generations`) | По Ст. 6 Конституции действует встроенный фильтр самой модели-генератора (локальные арт-фильтры не добавляются; ошибки модели возвращаются честно) |
| Синтез речи и многоголосие (TTS, `v11.6`) | `synthesize_voice_ogg()` (`llm.py#L2499-L2680`) | `fish` (**`s3-pro-free`**, `config.py#L47`) | Fish Audio (`api.fish.audio/v1/tts`) + авто-резолв 15 верифицированных голосов нейрошоу `TOSTERSCRIPT_FISH_VOICES` + многоголосая сборка диалогов `speakers=[...]` | `Fish s3-pro-free → Fish s2.1-pro-free → GeminiTTSClient → edge-tts` (или `Grok → Gemini → edge-tts`) |

---

## Ключевые механизмы `llm.py` и `style_coach.py`

### 1. Разрешение эндпоинта (OpenRouter / OpenCode Go / CliProxy) и KV-кэш
- `_resolve_endpoint(model_spec, session_key)` (`slavik_bot/llm.py#L539-L556`) направляет модели `openrouter/*` в OpenRouter (`_openrouter_headers()`, `X-Title: slavik-bot`), `opencode-go/*` — в OpenCode Go с детерминированным заголовком `x-opencode-session: ses_slavik_<sha256[:16]>` (`#L518-L528`), а остальные — в локальный `CliProxy`.
- Вместе со стабильным префиксом `build_static_system_prompt()` это обеспечивает высокий prompt cache hit.

### 1.5. Нативное мультимодальное видео-зрение и слух с таймкодами (`v11.4–v11.6`, `llm.py#L1265-L1660`, `link_digest.py`)
- Основная модель чата не декодирует видеопотоки, поэтому для понимания видео в динамике подключён OpenRouter `openrouter/stealth/tinsel-alpha` (`Settings.default_video_model` в `config.py`, настраивается через админ-панель `video_model` и тарифицируется `$0/$0` в `pricing.py`).
- `_prepare_video_for_tinsel()` проверяет наличие видеопотока (`if not vcodec: return b"", "video/mp4", info` — защита `v11.5.2` от `ffmpeg rc=234` на чистых аудиофайлах), контейнер и размер: MP4/MOV `<=12 МБ` идут напрямую без перекодирования, а WebM/MKV, нарезки `[start_sec, end_sec]` и тяжёлые клипы транскодируются в компактный MP4 (H.264, `480p`, `<=12 МБ`).
- Поскольку `video_url` в `stealth/tinsel-alpha` не декодирует встроенную аудиодорожку, `video_describe()` запускает параллельно `extract_clip_audio_ogg()` + `transcribe_audio(..., timestamps=True)` с жёстким таймаутом `25s` через живой прямой Google GenAI (`gemini-2.5-flash` → `gemini-2.5-flash-lite`) и объединяет оба потока (`visual` + `Речь/аудиодорожка` с таймкодами `[MM:SS]` и спикерами). Это позволяет Славику не только смотреть присланные видео и тренды, но и слышать речь для перевода, дубляжа и самопроверки мешапов.
- При отсутствии ключа OpenRouter или ошибке API (включая встроенный HTTP 200 `{"error": ...}`) срабатывает автоматический fallback на 8-кадровый контакт-лист с таймкодами (`_build_timestamped_contact_sheet()`) через `vision_describe()`.

### 2. Каскад `chat_complete()` и защита от сбоев
- Бюджет `CHAT_FALLBACK_BUDGET_SEC = 150.0` (`llm.py#L94`) ограничивает суммарное время перебора резервных моделей; опциональный параметр `timeout: Optional[float] = None` в `chat_complete()` (`llm.py#L905-L920`) пробрасывается напрямую в транспорт `httpx.AsyncClient.post(..., timeout=rem_budget)`.
- Если модель потратила лимит на рассуждения (`finish_reason == "length"`), `chat_complete()` повторяет запрос один раз на той же модели с `reasoning_effort="none"`.
- Инлайн-вызовы инструментов (`DSML` / `<tool_call>`) спасаются только вне Markdown-кода.

### 3. SystemOne (`gemini-decision-1`), `DecisionProviderCooldownError` и скоринг чанков
- `decision_evaluate()` (`llm.py#L589-L695`) оценивает словарь бинарных вопросов `noul` за один запрос; при сбое может падать на `gpt-6-luna-decision`.
- Подкласс `DecisionProviderCooldownError(RuntimeError)` (`llm.py#L101-L102`) отделяет недоступность провайдера (`decision="provider_cooldown"`) от осмысленной тишины (`decision="skip"`).
- `score_chat_chunks()` (`llm.py#L755-L865`) параллельно оценивает батчи истории и при отказе SystemOne переключается на не-Google LLM JSON-ранжировщик.

### 4. Скрытый режиссёр стиля `StyleCoach` и анти-повтор гэгов (`slavik_bot/style_coach.py`)
- Работает на `opencode-go/glm-5.3-flash` (`DEFAULT_STYLE_COACH_MODEL`) в двух режимах: скрытый пред-бриф перед ходом (`style_coach_enabled == "1"`) и явный инструмент `style_consult`.
- Zero-LLM детектор `detect_overused_bot_motifs()` (`style_coach.py#L128-L163`) с нормализацией беглых гласных `_motif_root_key()` передаёт предупреждение `⚠️ УЖЕ ЗАЕЗЖЕННЫЕ МОТИВЫ` в `build_style_coach_context()` (`4 400` симв.), пресекая залипание гэга при смене темы.
- Выполняется строго fail-open с транспортным таймаутом и пропуском тривиальных пингов через `should_skip_style_coach_trivial()`.

### 5. Политика безопасности изображений и Ст. 6 Конституции
- **Для генерации артов (`ArtPipeline` / `generate_art`):** согласно Статье 6 Конституции (`AGENTS.md`), локальные текстовые и визуальные NSFW-фильтры сняты — решение принимает встроенный фильтр самой модели генерации.
- **Для входящих/веб/песочница-медиа (`MediaEgressGate` → `check_image_safety()`):** сохраняется fail-closed классификатор, проверяющий до 4 кадров анимированных GIF/WebP, кэширующий вердикты по SHA-256 с учётом `allow_nsfw` и применяющий красные линии даже в 18+ чатах.

---

## Голосовой контур `v11.6`: Fish Audio `s3-pro-free`, каст нейрошоу ТостерСкрипт и многоголосие

- **STT (`transcribe_audio()`, `llm.py#L2078-L2230`):** приоритетно идёт напрямую в Google GenAI по цепочке `("gemini-2.5-flash", "gemini-2.5-flash-lite", "gemini-3-flash-preview")` с ротацией `GOOGLE_GENAI_API_KEYS`, кэшированием недоступных для новых проектов ключей в `_gemini_dead_km` при `HTTP 404 ("new users")` (чтобы не прерывать цикл до рабочих ключей), фильтром отказов `is_stt_refusal()` и опциональным режимом `timestamps=True` (`[MM:SS]` + разделение спикеров для анализа видео и дубляжа). Резерв — CliProxy `input_audio` с 30-минутным circuit-breaker.
- **Fish Audio `s3-pro-free` (`config.py#L47`, `llm.py#L2517-L2650`):** основная бесплатная модель TTS (нативный 48 kHz `OggS` Opus + перевод русских эмо-тегов `[смеётся]` → `[laugh]`, `[поёт]` → `[singing]`), с автоматическим резервом на `s2.1-pro-free`, затем `GeminiTTSClient` и `edge-tts`.
- **Верифицированный каст голосов нейрошоу ТостерСкрипт (`slavik_bot/fish_voice.py#L33-L105`):** содержит 15 проверенных на Fish Audio голосов персонажей (`TOSTERSCRIPT_FISH_VOICES`: Тостер, Гемини, Гемма, Клод/Опус, Дипсик, Мистраль, ЧатГПТ, Грок, Кодекс, Чат Твича, ГигаЧат, Перплексити, ЯндексГПТ, Минимакс, Алиса). Функция `resolve_fish_character_voice()` автоматически переводит имя персонажа (в т.ч. падежные формы вроде «голос геммы») в точный hex `voice_id`, а `search_toster_cast_voices()` поднимает фандомный каст наверх выдачи в чатах ТостерСкрипт и при поиске по имени (как в `voice_settings`, так и в `search_voices()` песочницы).
- **Многоголосая озвучка на Fish Audio `s3-pro-free`:** поддерживается напрямую в `synthesize_voice_ogg(..., speakers=[...])` (разбирает диалог `Спикер: реплика`, синтезирует каждую строку отдельным голосом Fish `s3-pro-free` и плавно склеивает через `ffmpeg` с паузой `0.20с` и выравниванием `dynaudnorm`), а также через студийные хелперы `build_multivoice_track()` и `dub_video()` в `slavik_bot/sandbox_audio_mashup.py` (см. [Инструменты, Docker-песочница, видео-студия, Kimo MCP и навыки](./tools-sandbox-and-skills.md)).

---

## Персоны, канон и трёхслойная сборка промпта (`slavik_bot/persona.py`)

1. **`build_static_system_prompt(persona, chat, stickers)` (`persona.py#L290-L340`):** байт-стабильный системный префикс (6 пресетов `DEFAULT_PERSONAS` с привязкой к голосам Fish Audio, матрица 54 инструментов `AUTONOMOUS_SKILLS_RULES` включая субагента `video_director`, правила цитат `QUOTE_STYLE_RULES`, защита `UNTRUSTED_DATA_RULES`, до 12 стикеров). В `v11.6–v11.7` блок самопознания (`persona.py#L51-L52`) обновлён под `Fish Audio (s3-pro-free)`, подбор голосов под тему чата (каст ТостерСкрипт и многоголосие вместо залипания в дефолтный тембр), просмотр/перевод/дубляж присланных видео, поиск трендов в X/TikTok и делегирование сложного монтажа в `video_director` (`gpt-6.2-sol`). Бюджет `≤ 18 500` соблюдается (`18 149` симв. при 12 стикерах).
2. **`SLAVIK_SELF_CORE` (`persona.py#L180-L185`):** байт-стабильное ядро канона, добавляется в кэшируемый `stable_world_block` только для персоны `slavik`.
3. **`build_dynamic_context_block(...)` (`persona.py#L388-L720`):** изменчивый per-turn блок (время `UTC+5`, метаданные чата/собеседника, квоты, память, лор, `[СРЕДА КОНТЕЙНЕРА]`, последние действия и состояние игр).

---

## Связанные страницы
- [Инструменты, Docker-песочница, видео-студия, Kimo MCP и навыки](./tools-sandbox-and-skills.md)
- [Жизненный цикл хода в Telegram, контекст и антибан-доставка](./telegram-turn-lifecycle.md)
- [Визуальный контур: RefEngine, арты, TurnAlbum, Visual QA и безопасность медиа](./visual-refs-art-and-safety.md)
- [Наблюдаемость, 6-фазный Waterfall, Экзамен 20/20, Shadow Bench (229) и ИИ-Оценщик](./observability-exams-and-ai-reviewer.md)
- [Конфигурация, деплой, CLI-утилиты и тестовая база](../reference/config-deployment-and-tests.md)
