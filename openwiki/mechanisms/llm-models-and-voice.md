---
type: "Механизм"
title: "LLM-шлюз, видео-зрение, голос и персона Славика"
description: "Уровень 3: маршрутизация LLMClient (OpenCode Go, CliProxy, OpenRouter), Decision-1, Vision, нативное видео-зрение stealth/tinsel-alpha + параллельный STT, STT/TTS, 6-регистровый StyleCoach и трёхслойная сборка промптов persona.py (v11.4)."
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
    at: 2026-12-07T14:51:22.444Z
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
generated: { by: "antigravity", at: "2026-12-07T14:51:22.444Z" }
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
    CLIENT -->|"prefix openrouter/* (video_describe)"| OR["OpenRouter (stealth/tinsel-alpha, max_tokens=64000)"]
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
| Нативное видео-зрение (`v11.4`) | `video_describe()` (`llm.py#L1423-L1635`) | `openrouter/stealth/tinsel-alpha` (`$0/$0` в `pricing.py`) | OpenRouter (`OPENROUTER_BASE_URL`, `video_url` base64 MP4/MOV, `max_tokens=64000`) + параллельный STT (`timeout=25s`) | Авто-конвертация WebM/MKV/крупных клипов в компактный MP4 (`<=12 МБ`) через `_prepare_video_for_tinsel()`; при недоступности OpenRouter или встроенной HTTP-200 `{"error": ...}` — автоматический fallback на 8-кадровый контакт-лист с таймкодами + `vision_describe()` |
| Режиссёр стиля (`StyleCoach`) | `generate_style_coach_hint()` (`style_coach.py#L255`) | `opencode-go/glm-5.3-flash` (`DEFAULT_STYLE_COACH_MODEL`, не подменяется) | OpenCode Go / CliProxy (fail-open, транспортный `timeout=12s` в `llm.chat_complete`) | При сбое/таймауте возвращает `ok=False`, не задерживая основной ход; управляется глобальным тумблером Owner |
| Быстрый классификатор и скоринг чанков | `decision_evaluate()` / `score_chat_chunks()` (`llm.py#L585`, `#L755`) | `gemini-decision-1` | OpenCode Go SystemOne | `gpt-6-luna-decision` (для текста); в `score_chat_chunks` — fallback на LLM JSON-ранжировщик `_score_batch_llm_fallback` |
| Модерация веб/песочница-медиа (fail-closed) | `check_image_safety()` (`llm.py#L1255`) | `gemini-decision-1` (мультимодальный) | SystemOne (`allow_fallback=False`) + 10-мин cooldown при `429` | При `429` OpenCode Go пропускает `opencode-go/*` → CliProxy Vision (`gpt-6.1-terra` и резервы) → прямой Google GenAI Vision → при полном отказе `safe=False` (`fail_closed`) |
| Семантические эмбеддинги | `embed_texts()` (`llm.py#L539`) | `opencode-go/gemini-embedding-2` (768d) | OpenCode Go Embeddings | Без подмены модели ради совместимости векторного индекса |
| Распознавание речи (STT) | `transcribe_audio()` (`llm.py#L1691`) | Прямой Google GenAI (`gemini-3-flash-preview → 3.8 → 2.0`) | Ротация `GOOGLE_GENAI_API_KEYS` + фильтр `is_stt_refusal()` (`llm.py#L187`) | Резерв CliProxy `input_audio` с 30-мин circuit-breaker; `StreamMoments` также передаёт `audio_model` в `transcribe_audio` |
| Генерация и правка изображений | `generate_image()` (`llm.py#L1759`) | `gpt-image-2.6` | CliProxy (`/chat/completions` для Gemini с рефами, `/images/edits`, `/images/generations`) | По Ст. 6 Конституции действует встроенный фильтр самой модели-генератора (локальные арт-фильтры не добавляются; ошибки модели возвращаются честно) |
| Синтез речи (TTS) | `synthesize_voice_ogg()` (`llm.py#L2041`) | `fish` (`s2.1-pro-free`) | Fish Audio (`api.fish.audio/v1/tts`) | `Fish → GeminiTTSClient (4 модели × до 5 ключей) → edge-tts` (или `Grok → Gemini → edge-tts`) |

---

## Ключевые механизмы `llm.py` и `style_coach.py`

### 1. Разрешение эндпоинта (OpenRouter / OpenCode Go / CliProxy) и KV-кэш
- `_resolve_endpoint(model_spec, session_key)` (`slavik_bot/llm.py#L539-L556`) направляет модели `openrouter/*` в OpenRouter (`_openrouter_headers()`, `X-Title: slavik-bot`), `opencode-go/*` — в OpenCode Go с детерминированным заголовком `x-opencode-session: ses_slavik_<sha256[:16]>` (`#L518-L528`), а остальные — в локальный `CliProxy`.
- Вместе со стабильным префиксом `build_static_system_prompt()` это обеспечивает высокий prompt cache hit.

### 1.5. Нативное мультимодальное видео-зрение (`v11.4`, `llm.py#L1260-L1635`, `link_digest.py`)
- Основная модель чата не декодирует видеопотоки, поэтому для понимания видео в динамике в `v11.4` подключён OpenRouter `openrouter/stealth/tinsel-alpha` (`Settings.default_video_model` в `config.py`, настраивается через админ-панель `video_model` и тарифицируется `$0/$0` в `pricing.py`).
- `_prepare_video_for_tinsel()` проверяет контейнер и размер: MP4/MOV `<=12 МБ` идут напрямую без перекодирования, а WebM/MKV, нарезки `[start_sec, end_sec]` и тяжёлые клипы транскодируются в компактный MP4 (H.264, `480p`, `<=12 МБ`), так как провайдер Stealth возвращает HTTP 400 на WebM/MKV.
- Поскольку `video_url` в `stealth/tinsel-alpha` не декодирует встроенную аудиодорожку, `video_describe()` запускает параллельно `extract_clip_audio_ogg()` + `transcribe_audio()` с жёстким таймаутом `25s` (чтобы ретраи STT не задерживали видео-описание) и объединяет оба потока (`visual` + `transcript`). При отсутствии ключа OpenRouter или ошибке API (включая встроенный HTTP 200 `{"error": ...}`) срабатывает автоматический fallback на 8-кадровый контакт-лист с таймкодами (`_build_timestamped_contact_sheet()`) через `vision_describe()`.
- В `link_digest.py` для YouTube Shorts, TikTok, Instagram Reels и X-видео без субтитров подключён лёгкий авто-fallback через `download_external_media(max_height=480)` + `llm.video_describe()`.

### 2. Каскад `chat_complete()` и защита от сбоев
- Бюджет `CHAT_FALLBACK_BUDGET_SEC = 150.0` (`llm.py#L94`) ограничивает суммарное время перебора резервных моделей; опциональный параметр `timeout: Optional[float] = None` в `chat_complete()` (`llm.py#L905-L920`) пробрасывается напрямую в транспорт `httpx.AsyncClient.post(..., timeout=rem_budget)`, чтобы короткие вызовы вроде `StyleCoach` не зависали на 59+ секунд.
- Если модель потратила лимит на рассуждения (`finish_reason == "length"`), `chat_complete()` повторяет запрос один раз на той же модели с `reasoning_effort="none"`.
- Инлайн-вызовы инструментов (`DSML` / `<tool_call>`) спасаются только вне Markdown-кода.

### 3. SystemOne (`gemini-decision-1`), `DecisionProviderCooldownError` и скоринг чанков
- `decision_evaluate()` (`llm.py#L589-L695`) оценивает словарь бинарных вопросов `noul` за один запрос; при сбое может падать на `gpt-6-luna-decision`.
- В `v11.0` добавлен типизированный подкласс `DecisionProviderCooldownError(RuntimeError)` (`llm.py#L101-L102`), который выбрасывается при активном или только что сработавшем HTTP 429 cooldown OpenCode Go (`llm.py#L604`, `#L667`). Это позволяет `tg_client.py` и аналитике БД строго отделять недоступность провайдера (`decision="provider_cooldown"`) от осмысленной тишины (`decision="skip"`).
- `score_chat_chunks()` (`llm.py#L755-L865`) параллельно оценивает батчи истории и при отказе SystemOne переключается на не-Google LLM JSON-ранжировщик.

### 4. Скрытый режиссёр стиля `StyleCoach` и анти-повтор гэгов (`slavik_bot/style_coach.py`)
- Работает на `opencode-go/glm-5.3-flash` (`DEFAULT_STYLE_COACH_MODEL`) в двух режимах: скрытый пред-бриф перед ходом (`style_coach_enabled == "1"`) и явный инструмент `style_consult` (виден модели **только** при `style_coach_enabled == "1"`, причём `intensity` ограничен сверху глобальной настройкой Owner; в `v11.0+` принимает и один параметр `goal`, позволяя Славику советоваться с GLM о смелом ходе без переспрашивания человека).
- В `v11.1` промпт `DEFAULT_STYLE_COACH_PROMPT` (`style_coach.py#L58-L77`) откалиброван по результатам слепого A/B-тестирования на 20 многоходовых диалогах (`16/20` на `gpt-6.1-terra`, `15/20` по большинству 3 независимых судей): сохранён острый спор и яркие конкретные образы на подколах/дебатах без скатывания в сухую лекцию и без дежурных выпадов «сам такой / зеркало», при этом на усталость, благодарность или прощание закреплён простой человечный минимум (короткое «Пасиба», тёплая практичная деталь или `[SILENT]`), а на дефект собственного результата — вектор на немедленную самостоятельную правку без самовольной перерисовки чужих рисунков.
- В `v11.1` zero-LLM детектор `detect_overused_bot_motifs()` (`style_coach.py#L128-L163`) дополнен нормализацией русских беглых гласных `_motif_root_key()` (склеивает формы вроде `сухпаёк` / `сухпайком` в единый корень) и передаёт предупреждение `⚠️ УЖЕ ЗАЕЗЖЕННЫЕ МОТИВЫ` в `build_style_coach_context()` (`style_coach.py#L165-L315`, лимит `4 400` симв.) по последним до 8 репликам самого Славика (`recent_bot_replies`), пресекая залипание гэга при смене темы. Помимо этого контекст включает `SLAVIK_SELF_CORE`, `self_lore`, `daily_vibe`, `relationship_brief`, `golden_replies`, `recalled_memory`, `associations_text`, `matched_stickers`, локальные мемы сейфа и `capabilities_hint`.
- `_compact_recent_dialogue()` (`style_coach.py#L84`) сохраняет метку `Owner (с аккаунта Славика)` без подмены на `Owner`.
- Выполняется строго fail-open с транспортным таймаутом `timeout` в `llm.chat_complete(..., timeout=eff_timeout)`: при таймауте или сбое возвращает `ok=False`, не ломая основной ответ. Для тривиальных 1–2-словных пингов («ты тут?» / «ты здесь?») и буквальных команд эхо-цитирования работает `should_skip_style_coach_trivial()` (`style_coach.py#L426-L437`), экономя 4–6 секунд на ход.

### 5. Политика безопасности изображений и Ст. 6 Конституции
- **Для генерации артов (`ArtPipeline` / `generate_art`):** согласно Статье 6 Конституции (`AGENTS.md`), локальные текстовые и визуальные NSFW-фильтры сняты — решение принимает встроенный фильтр самой модели генерации, а ошибки модели честно передаются пользователю.
- **Для входящих/веб/песочница-медиа (`MediaEgressGate` → `check_image_safety()`):** сохраняется fail-closed классификатор (`llm.py#L1255-L1520`), который игнорирует пользовательский `context_hint`, проверяет до 4 кадров анимированных GIF/WebP, кэширует вердикты по SHA-256 с учётом `allow_nsfw` и применяет красные линии (CSAM/жесть/экстремизм) даже в 18+ чатах.

---

## Голосовой контур: STT, Fish Audio и Gemini TTS

- **STT (`transcribe_audio()`, `llm.py#L1691`):** при наличии `GOOGLE_GENAI_API_KEYS` идёт напрямую в Google GenAI с ротацией ключей, фильтрацией отказов через `is_stt_refusal()` (`llm.py#L187`) и учётом в `_dispatch_usage(subsystem="audio")`. Резерв — CliProxy `input_audio` с 30-минутным circuit-breaker.
- **TTS (`synthesize_voice_ogg()`, `llm.py#L2041`):** приоритезирует `Fish Audio s2.1-pro-free` (готовый `OggS` 48 kHz Opus, перевод русских тегов `[смеётся]` → `[laugh]`, `[поёт]` → `[singing]`), затем `GeminiTTSClient` (30 голосов, Anti-Decay chunking до 350 симв., диалоги на 2 спикера) и резервный `edge-tts`.

---

## Персоны, канон и трёхслойная сборка промпта (`slavik_bot/persona.py`)

1. **`build_static_system_prompt(persona, chat, stickers)` (`persona.py#L290-L340`):** байт-стабильный системный префикс (6 пресетов `DEFAULT_PERSONAS` с привязкой к голосам Fish Audio, матрица 53 инструментов `AUTONOMOUS_SKILLS_RULES`, правила цитат `QUOTE_STYLE_RULES`, защита `UNTRUSTED_DATA_RULES`, до 12 стикеров). В `v11.4` (по итогам Review #9) усилено правило #6 (`persona.py#L39`: сверка собственных прошлых реплик через `chat_search` и историю выше перед любой уступкой оппоненту — анти-поддакивание) и заменена строка #55 на контекстно-адаптивное поведение при раскрытии модели/стека в истории чата, а также обновлён блок самопознания под `inspect_video` и FFmpeg-студию. Жёсткий бюджет `≤ 18 500` символов соблюдается с запасом (`16 978` SFW / `17 314` NSFW с 12 стикерами).
2. **`SLAVIK_SELF_CORE` (`persona.py#L180-L185`, `1 120 < 1 400` симв.):** байт-стабильное ядро канона (живой парень по характеру, естественное объяснение сохранённой Owner аватарки с аниме-девочкой, прежний жилец Рейнхард, вкусы и ремесло). В боевых ходах `tg_client.py` кладёт его в префикс-кэшируемый `stable_world_block` **только** для персоны `slavik` (передавая `include_self_core=False` в `build_dynamic_context_block`), чтобы не раздувать `static_sys` и не смешивать канон с альтернативными персонами.
3. **`build_dynamic_context_block(...)` (`persona.py#L388-L720`):** изменчивый per-turn блок (время `UTC+5`, метаданные чата/собеседника, квоты, память, разделённые блоки `БАЗА ЛОРА СООБЩЕСТВА`, `### О СЕБЕ`, `### ВСПЛЫЛО В ГОЛОВЕ`, `living_engine`, медиа-сейф, топики, активные арты, `[СРЕДА КОНТЕЙНЕРА]`, последние действия, а также анти-спойлерное публичное состояние активной игры или приватное ЛС-досье Рассказчика `active_game_dm_brief`).

---

## Связанные страницы
- [Жизненный цикл хода в Telegram, контекст и антибан-доставка](./telegram-turn-lifecycle.md)
- [Визуальный контур: RefEngine, арты, TurnAlbum, Visual QA и безопасность медиа](./visual-refs-art-and-safety.md)
- [Наблюдаемость, 6-фазный Waterfall, Экзамен 20/20, Shadow Bench (229) и ИИ-Оценщик](./observability-exams-and-ai-reviewer.md)
- [Конфигурация, деплой, CLI-утилиты и тестовая база](../reference/config-deployment-and-tests.md)
