---
type: "Справочник"
title: "Конфигурация, деплой и тестовая база"
description: "Уровень 4: переменные окружения Settings (вкл. custom OpenAI-совместимый провайдер, OpenCode Go, OpenRouter, OpenCode Go Muse Ember, CliProxy, Fish Audio s3-pro-free, опциональный Camofox deploy/browser/), карта директорий (133 тестовых файла, 258 кейсов Shadow Bench), Конституция AGENTS.md, Docker-слои, CLI-скрипты и словарь терминов."
tags:
  - reference
  - config
  - docker
  - tests
  - glossary
  - cli
verified:
  - by: openwiki/0.9.0
    at: 2026-12-24T08:51:57.445Z
sources:
  - id: openwiki-source-8037e2358a2c4f9b2c722a11
    resource: repo://AGENTS.md
  - id: openwiki-source-932ce99464d75cc35a0dbbec
    resource: repo://sandbox_image/Dockerfile
  - id: openwiki-source-9c2610b5e8e052a58b894f41
    resource: repo://sandbox_image/Dockerfile.extend
  - id: openwiki-source-e9c8ba6b710b5e6ce730a19b
    resource: repo://sandbox_image/Dockerfile.v5
  - id: openwiki-source-8610a9e6344cc53b9dbe4b92
    resource: repo://scripts/ai_review_cli.py
  - id: openwiki-source-ad6f850dae30dcf7a4b786d0
    resource: repo://scripts/archive/bootstrap_v50_portraits.py
  - id: openwiki-source-b59c2da2d520487e29f57f70
    resource: repo://scripts/art_replay.py
  - id: openwiki-source-e5b6557618c62224deda4b4d
    resource: repo://scripts/auth_telegram.py
  - id: openwiki-source-a8b32920effe8c310b5facb0
    resource: repo://scripts/backfill_vault_titles.py
  - id: openwiki-source-98102ef5b50e11199f5ff580
    resource: repo://scripts/build_sandbox.sh
  - id: openwiki-source-a3a9d00f95362495f93ac123
    resource: repo://scripts/cleanup_solution_cards.py
  - id: openwiki-source-49d7f243b2f8cc493553bb43
    resource: repo://scripts/pre_deploy_check.py
  - id: openwiki-source-cc7d591773d1b2af9ca25944
    resource: repo://scripts/run_ablation_exam.py
  - id: openwiki-source-d0259806d7934bf10ae6ea3e
    resource: repo://scripts/run_omni_polygon.py
  - id: openwiki-source-1c57b0c458678a3ac6b37d6c
    resource: repo://scripts/run_shadow_bench.py
  - id: openwiki-source-2f38195307cd9aaac1f44bd6
    resource: repo://scripts/run_slavik_exam.py
  - id: openwiki-source-0d397c96fd7841323d21bfac
    resource: repo://slavik_bot/config.py
  - id: openwiki-source-9e76a01d47630142af327136
    resource: repo://slavik_bot/shadow_bench/suite.py
  - id: openwiki-source-aeb163aedc3d672259fcb117
    resource: repo://slavik_bot/shadow_bench/v35.py
  - id: openwiki-source-df076c588ed1528ddb543772
    resource: repo://tests/test_audit_fixes.py
  - id: openwiki-source-a8687f57c4bc3b41db0c0140
    resource: repo://tests/test_v343_perception_and_exam.py
  - id: openwiki-source-54dfed9a2a1a6265c6d787b2
    resource: repo://tests/test_v89_openwiki_p1_fixes.py
  - id: openwiki-source-498f2316aad080cb291fdedd
    resource: repo://tests/test_v90_root_cause_upgrades.py
  - id: openwiki-source-79178aca217342780a390a85
    resource: repo://tests/test_v93_shadow_bench.py
generated: { by: "codex", at: "2026-12-24T08:51:57.445Z" }
---

# Конфигурация, структура репозитория, тесты и словарь терминов

Для автономной проверки выполните `PYTHONPATH=. .venv/bin/python scripts/run_ablation_exam.py --preset v35_24 --dry-run --out "$(mktemp -d)"`. Для сравнения настоящих моделей уберите --dry-run, укажите --db и новый пустой приватный каталог. Из исходной БД читаются только настройки.

Для быстрой проверки доступен `--preset golden15`. Выбирайте отдельный `--out` на каждую ревизию и конфигурацию. Под `--scratch-dir` выделите собственный каталог с правами 0700 и запасом места для копий базы. Сохраните исходный JSON перед выборочным повтором, поскольку обработка старых ошибок учитывает режим до отбора ключей.


> **Аналогия:** это паспорт и электросхема проекта. Если нужно быстро узнать, какая переменная окружения отвечает за ключ провайдера, из каких слоёв собран Docker-образ песочницы, каким скриптом прогнать «Экзамен» или что означает термин вроде «конформный допуск Eq. 1» или `CAPTION_ONLY_TRAP` — всё собрано на этой странице.

---

## Конфигурация `Settings` (`slavik_bot/config.py`)

Настройки загружаются из `.env` в корне репозитория (`load_dotenv(BASE_DIR / ".env")`). Большинство модельных и поведенческих параметров впоследствии можно переопределять на лету в SQLite через Slavik Control Panel.

> [!IMPORTANT]
> В документации приведены **только имена** переменных окружения и открытые дефолты из `config.py`. Фактические ключи, токены, телефоны и сессии хранятся исключительно в локальном `.env` и `data/` (защищены `.gitignore` и `.openwikiignore`).

| Переменная окружения | Поле `Settings` | Дефолт в коде | Назначение |
| :--- | :--- | :--- | :--- |
| `TELEGRAM_API_ID` | `telegram_api_id` | `0` | API ID приложения Telegram MTProto |
| `TELEGRAM_API_HASH` | `telegram_api_hash` | `""` | API Hash Telegram (секрет) |
| `TELEGRAM_PHONE` | `telegram_phone` | `""` | Номер телефона юзербота для первичной авторизации |
| `TELEGRAM_DEVICE_MODEL` | `telegram_device_model` | `"MindGame Desktop"` | Модель устройства в сессии Telethon |
| `OWNER_ID` | `owner_id` | `1529155574` | Числовой Telegram ID владельца (Embro) |
| `OWNER_USERNAME` | `owner_username` | `"Embir1"` | Юзернейм владельца |
| `BOT_NAME` | `bot_name` | `"Славик"` | Базовое отображаемое имя |
| `OPENCODE_GO_BASE_URL` | `opencode_go_base_url` | `"https://opencode.ai/zen/go/v1"` | Базовый URL OpenCode Go |
| `OPENCODE_GO_API_KEY` | `opencode_go_api_key` | `""` | Ключ OpenCode Go (`glm-5.3-flash`, `glm-5.4`, `deepseek-v4.1-flash`, `gemini-decision-1`, `gemini-embedding-2`; секрет) |
| `OPENROUTER_BASE_URL` / `OPENROUTER_API_KEY` | `openrouter_base_url`, `openrouter_api_key` | `"https://openrouter.ai/api/v1"` / `""` | OpenRouter для видео-зрения (`meta/muse-ember-1.1:free`), `scaledown/classify-1` и STT (`word_times`; секрет) |
| `CUSTOM_LLM_BASE_URL` / `CUSTOM_LLM_API_KEY` / `CUSTOM_LLM_MODELS` | `custom_llm_*` | `""` | Произвольный OpenAI-совместимый провайдер (`custom/<имя>`), также редактируется в панели (секрет ключа скрыт через `SECRET_SETTINGS`) |
| `CLIPROXY_BASE_URL` | `cliproxy_base_url` | `"http://127.0.0.1:8317/v1"` | Локальный CliProxy для GPT/Gemini/Image/Grok |
| `CLIPROXY_API_KEY` | `cliproxy_api_key` | `""` | Ключ локального CliProxy (секрет) |
| `CLIPROXY_MANAGEMENT_PASSWORD` | `cliproxy_management_password` | `""` | Опциональный пароль CliProxy Management API для виджета квот аккаунтов (`/api/v2/providers/health`; также можно сохранить в SQLite из панели; секрет) |
| `FISH_AUDIO_API_KEY` | `fish_audio_api_key` | `""` | Ключ Fish Audio TTS и каталога голосов (секрет) |
| `TOSTER_ARCHIVE_DB` | `toster_archive_db` | `"/home/hermes/projects/toster-archive/data/toster.db"` | Путь к read-only SQLite-базе внешнего сервиса `toster-archive` |
| `TOSTER_ARCHIVE_CHATS` | `toster_archive_chats` | `"-1002567687026,-1001953788663,-1003931608844"` | Список `chat_id` (плюс ЛС с Embro), где предлагается чат-скоуп инструмент `toster_archive` |
| `FISH_AUDIO_MODEL` | `fish_audio_model` | `"s3-pro-free"` | Модель синтеза Fish Audio (48 kHz Opus, 20 верифицированных голосов каста ТостерСкрипт) |
| `DEFAULT_VIDEO_MODEL` / `DEFAULT_VIDEO_DIRECTOR_MODEL` | `default_video_model`, `default_video_director_model` | `"opencode-go/muse-ember-1.1"` / `"gpt-6.2-sol"` | Модели видео-зрения и субагента-режиссёра монтажа `video_director` |
| `GOOGLE_GENAI_API_KEYS` / `GOOGLE_GENAI_API_KEY` | `google_genai_api_keys` | `()` | Список ключей Google GenAI через запятую для ротации Gemini TTS/STT (секрет) |
| `GEMINI_TTS_MODEL` | `gemini_tts_model` | `"gemini-3.8-flash-tts"` | Первичная модель Gemini TTS |
| `TAVILY_API_KEY` *(legacy / опционально)* | `tavily_api_key` | `""` | Устаревшая опция; штатный веб-поиск работает без ключей через `free_web_search.py` (Exa / Parallel / Keenable / DDGS) |
| `SLAVIK_BROWSER_URL` *(в `browser.py`)* | — | `"http://127.0.0.1:9381"` | Адрес изолированного контейнера Camofox (`deploy/browser/install.sh`) для `browser` и `browser_agent` |
| `WEB_HOST` / `WEB_PORT` | `web_host`, `web_port` | `100.85.202.124` / `8790` | Адрес Tailscale и порт Slavik Control Panel |
| `WEB_PANEL_TOKEN` | `web_panel_token` | `""` | Мастер-токен входа в веб-панель (секрет) |
| `SLAVIK_VERSION` *(в `telemetry.py`)* | — | короткий `git rev-parse --short HEAD` | Штамп версии в трейсах, снапшотах и экзаменах |

### Ключевые встроенные константы `Settings` (`config.py:65-84`)
- **Модели по умолчанию:** чат — `gpt-6.1-terra`, aux — `opencode-go/deepseek-v4.1-flash`, STT — `gemini-3.8-flash`, видео-зрение — `opencode-go/muse-ember-1.1`, режиссёр монтажа — `gpt-6.2-sol`, арт — `gpt-image-2.6`, TTS — `fish` (`s3-pro-free`), `default_reasoning_effort = "medium"`.
- **Дефолты дуэта и браузер-субагента (в `style_coach.py` и `browser_agent.py`):** стиль вход/выход `opencode-go/glm-5.3-flash`, советник `style_consult` — `opencode-go/glm-5.4`, браузер-субагент `browser_agent` — `opencode-go/deepseek-v4.1-flash`.
- **Антибан и буферы:** `global_max_msgs_per_min = 14`, `min_cross_chat_gap_sec = 1.5`, `max_burst_messages = 3`, `live_context_char_budget = 28000`, `max_stored_msgs_per_chat = 25000`.
- **Локальные пути:** `session_path = data/slavik`, `db_path = data/slavik.db`, `cache_dir = data/cache`.

---

## Карта файлов и директорий репозитория

| Директория / файл | Назначение |
| :--- | :--- |
| `slavik_bot/` | Основной пакет Python: точка входа (`main.py`), клиент Telegram (`tg_client.py`, `context_enrichment.py`, `history_sync.py`), LLM/голос/стиль (`llm.py`, `providers_health.py`, `style_coach.py`, `gemini_tts.py`, `fish_voice.py`, `persona.py`), Память 3.0 (`memory_engine/`, `memory.py`, `vector_memory.py`, `living_engine.py`), 54 инструмента + `toster_archive` и видео-студия (`tools.py`, `tool_domains/*`, `video_director.py`, `video_studio.py`, `archive_clips.py`, `word_splice.py`, `sandbox_audio_mashup.py`, `sandbox_video_helpers.py`, `kimo_mcp.py`, `stream_moments.py`, `sandbox_repl.py`, `sandbox_worker.py`, `skills_forge.py`, `games.py`, `clocktower/*`), визуал (`ref_engine.py`, `art_pipeline.py`, `album_batch.py`, `media_gate.py`, `sticker_pack.py`), квоты и доставка (`quotas.py`, `burst_sender.py`, `media_outbox.py`, `prompt_assembler.py`, `harness.py`), наблюдаемость и полигоны (`telemetry.py`, `pricing.py`, `telemetry_analytics.py`, `evolution_scoring.py`, `benchmark_suite.py`, `omni_polygon.py`, `shadow_bench/*`, `diagnostics.py`), веб-панель (`web_panel.py`, `web_ui.html`, `panel/routers/*`, `static/panel/*`). |
| `benchmarks/cases/` | Приватный JSON-каталог **258 кейсов** Shadow Bench (`A:78, B:10, C:28, D:43, E:19, F:58, G:16, K:6` · 100% покрытие всех **54** базовых тулов + `toster_archive`); исключён из публичного GitHub-репозитория, тесты корректно пропускаются через `@requires_catalog` при его отсутствии. |
| `deploy/browser/` | Dockerfile, `actions.mjs`, `start.sh` и `install.sh` для изолированного контейнера Camofox (`slavik-browser:1.13.0-4`, порт `127.0.0.1:9381`). |
| `skills/` | Markdown-рецепты (включая `video_studio.md`, `clocktower_snv.md`, `stream_moments.md`, `art_and_references.md`); монтируется в Docker-песочницу как `/skills:ro` и читается напрямую через `read_skill`. |
| `sandbox_image/` | 3 Dockerfile для многослойного образа `slavik-sandbox:v5` + единый скрипт сборки `scripts/build_sandbox.sh`. |
| `scripts/` | Активные утилиты оператора (`restart_guard.py`, `voice_exam.py`, `art_exam.py`, `mashup_bench.py`, `auth_telegram.py`, `run_slavik_exam.py`, `run_shadow_bench.py`, `run_omni_polygon.py`, `ai_review_cli.py`, `analyze_behavior.py`, `dream_dryrun.py`, `build_sandbox.sh`) + `scripts/archive/`. |
| `tests/` | **133 тестовых файла `test_*.py`** (700+ офлайн-тестов), включая `test_audit_fixes.py`, `test_peak8.py`, `test_browser.py`, `test_free_web_search.py`, `test_dec14_mega_upgrade.py` и **`test_duet_glm_art_browser_agent.py`** (дуэт GPT ↔ GLM, style/hand lock и хиральность кистей, `browser_agent` sync/background/tab guards, гейт/батчинг `gemini-embedding-2` и 100% паритет всех 32 настроек веб-панели). |
| `PRODUCT.md`, `DESIGN.md` | Спецификация продукта и дизайн-система **Slavik Minimalist Control Surface** (Light Paper / Dark Graphite). |
| `openwiki/`, `AGENTS.md`, `.openwikiignore` | Живая база знаний OpenWiki и расширенная **Конституция разработки Slavik Bot** (`AGENTS.md#L18-L41`: Славик как свободный обучаемый агент, запрет хардкода/костылей/искусственных ограничений, 4 рычага улучшений, речевая ДНК и 6 регистров, 10 статей + 6 правил операционного регламента + правила OpenWiki). |
| `data/` *(не в git)* | Runtime-данные: `slavik.db`, сессия Telethon, `data/logs/slavik_events.jsonl*`, `data/media_vault/`, `data/daily_life/`, `data/sandbox/`. |

---

## Слои Docker-образа песочницы (`sandbox_image/`)

```mermaid
flowchart LR
    BASE["python:3.12-slim + Dockerfile (ffmpeg, imageio, site_packages, uid 10001 sandbox)"] --> EXT["Dockerfile.extend (openpyxl, python-docx, xlsxwriter, pandas)"]
    BASE --> V5["Dockerfile.v5 → slavik-sandbox:v5 (Tesseract rus+eng, ImageMagick PDF, poppler, rsvg, gifsicle, шрифты, OpenCV, scipy, scikit-image, pymupdf, cairosvg, reportlab, weasyprint, pydub, soundfile, seaborn)"]
```

- Базовый `sandbox_image/Dockerfile` создаёт непривилегированного пользователя `sandbox` (`uid 10001`), задаёт `MPLBACKEND=Agg`, `HOME=/workspace` и переносит `MPLCONFIGDIR=/tmp/mpl` / `IPYTHONDIR=/tmp/ipython` (чтобы работать при `--read-only` корневой ФС).
- `sandbox_image/Dockerfile.v5` собирает актуальный продакшен-образ `slavik-sandbox:v5` с полным стеком OCR, CV, PDF, SVG, HTML→PNG, аудио и кириллических шрифтов (включая `Anton` и `Montserrat`), а также открывает `PDF` в `ImageMagick policy.xml` для изолированной среды без сети.
- **Воспроизводимая сборка (`scripts/build_sandbox.sh`):** единая команда `bash scripts/build_sandbox.sh` (поддерживает `--dry-run`) собирает всю цепочку слоёв в правильном порядке (`Dockerfile` → `Dockerfile.extend` → `Dockerfile.v5` → `slavik-sandbox:v5`).

---

## CLI-скрипты оператора (`scripts/`)

| Скрипт | Назначение и пример запуска |
| :--- | :--- |
| `scripts/auth_telegram.py` | Первичная интерактивная авторизация юзербота Telethon и создание файла сессии `data/slavik.session` (`python3 scripts/auth_telegram.py`). |
| `scripts/run_slavik_exam.py` | Запуск «Экзамена Славика» (`deterministic` или `--live`, опционально `--save` в `eval_runs` и `--json`). |
| `scripts/run_omni_polygon.py` | CLI 24-кейсового Полигона Omni AI (`chat_id = -1003090698883`): `list [--tier A\|B\|C] [--json]`, `export-prompts`, `record-verdict --file verdict.json [--no-snapshot]` для записи оценок ИИ-Экзаменатора в `eval_runs` (`mode="polygon"`). |
| `scripts/restart_guard.py` | Обязательная проверка перед рестартом `slavik-bot` на Kubik (`--minutes 20`): код 0 (`свободно`) / код 1 (`ЗАНЯТО`); с `v12.0` автоматически сбрасывает устаревшие записи от предыдущего процесса при событиях `lifecycle` `starting`/`ready`. |
| `scripts/mashup_bench.py` | Прогон конвейера архивных мешапов по `benchmarks/mashup_pipeline.json` (проверка качества нарезки, STT и склейки). |
| `scripts/run_shadow_bench.py` | CLI 252-кейсового **Shadow Branch Benchmark Engine** (тихий прогон без следов в проде): `list`, `run --suite smoke\|regressions\|field\|implicit\|frontier\|gauntlet\|full --media-mode mock\|real --replay-mode case\|both\|at_msg_id\|at_tip --save`, `diff --run <id>`, `branches`, `cleanup`, `promote-trace --trace-id <id>`, `overlay-examiner --run-id <id> --file ...`. |
| `scripts/dream_dryrun.py` | Прогон ночного «Сна» на копии БД без записи в прод с верификацией цитат и отчётом по стоимости/качеству. |
| `scripts/ai_review_cli.py` | Замкнутый цикл ИИ-Оценщика Antigravity: `status`, `pack [--format md|json]`, `submit --file review.json`, `snapshot --note ...`. |
| `scripts/analyze_behavior.py` | Офлайн-отчёт по поведению Славика из `slavik.db` + `slavik_events.jsonl` (вкл. `.gz`): `--hours 24`, `--chat-id ...` или разбор одного `--turn-id ...`. |
| `scripts/build_sandbox.sh` | Воспроизводимая однокомандная сборка всех слоёв Docker-образа `slavik-sandbox:v5` (есть режим `--dry-run`). |
| `scripts/archive/bootstrap_v50_portraits.py` | **Архивный одноразовый скрипт v5.0** — перенесён в `scripts/archive/`; обращался к legacy `db.add_experience` без `MemoryEngine` (в Памяти 3.0 не используется). |

---

## Тестовая база и жёсткие архитектурные контракты (`tests/`)

В `tests/` собрано **133 файла `test_*.py`** (700+ тестов), покрывающих все подсистемы бота: Память 3.0, Панель v2, RefEngine 2.0, песочницу, Fish Audio, наблюдаемость, видео-студию, архивные мешапы, Camofox `browser` (`test_browser.py`), бесплатный веб-поиск (`test_free_web_search.py`), арт-пайплайн (`test_dec14_mega_upgrade.py`, `test_v1520_art_director.py`), голос (`test_peak8.py`) и дуэт `GPT ↔ GLM` + `browser_agent` + паритет панели (`test_duet_glm_art_browser_agent.py`).

### Проверка v34.3 и обслуживание карточек

Сначала просмотрите предложенные пары. Автоматический режим рассматривает только активные `web_deep` в одной области. Явный диапазон означает ручное подтверждение всей группы глобальных записей, даже если тексты различаются. В примере остаётся №8, удаляется до 30 строк. До удаления скрипт создаёт отдельную закрытую копию базы рядом с оригиналом. Проверьте свободное место и каждую подпись в предварительном просмотре.

```bash
PYTHONPATH=. .venv/bin/python scripts/cleanup_solution_cards.py --db data/slavik.db --dry-run
PYTHONPATH=. .venv/bin/python scripts/cleanup_solution_cards.py --db data/slavik.db --merge-range 8:38 --dry-run
PYTHONPATH=. .venv/bin/python scripts/cleanup_solution_cards.py --db data/slavik.db --merge-range 8:38 --apply
```

[Теневой экзамен восприятия](../mechanisms/observability-exams-and-ai-reviewer.md) использует частную папку. В ней остаются копия данных, сценарии, результаты и HTML. Храните её вне публичного каталога. Для первой попытки укажите новую папку. Следующая команда продолжит тот же срез. Для нового среза выберите другое имя. Архив доступен только в разрешённых чатах при наличии базы шоу. Модели расходуют квоту, при ограничении маршрута код выхода 75 означает паузу.

```bash
PYTHONPATH=. .venv/bin/python scripts/run_ablation_exam.py --db data/slavik.db --out ~/exam-v343 --sample 12
PYTHONPATH=. .venv/bin/python scripts/run_ablation_exam.py --db data/slavik.db --out ~/exam-v343 --all
```

В `tests/test_v343_perception_and_exam.py` проверяются возврат списания за управление заданием с защитой жёсткой квоты, доставка воркера, обрыв до запуска альбома, чтение фактов и видимость данных в теневой ветке. Внешние вызовы подменены.

### Проверка v34.1 перед релизом

Запустите из корня проекта `.venv/bin/python scripts/pre_deploy_check.py`. Проверка сверяет размеры схем и обоих статических промптов, затем запускает обязательные файлы pytest, включая `tests/test_v341_astra_fixes.py`. Отсутствующий файл или ошибка дочернего процесса дают ненулевой код возврата. При передаче `--art` или `--orders` скрипт проверяет также воспроизведение заказа. Только явный `--draw` запускает платный рендер. Для постановки без рендера тоже нужны модели и доступные референсы.

Регрессионные тесты используют временную SQLite и подменяют сетевые границы. Они проверяют права правки, версии сообщений, сохранение противоречивых фактов и слотов изображений, маршруты, учёт сна, охват дайджеста и сбои доставки уведомлений. Рабочая конфигурация и результат в Telegram требуют отдельной проверки. См. [границы подсистем](../architecture/system-map.md).

### Обслуживание старых векторов auto_photo

Предварительный просмотр открывает базу только для чтения.

```bash
.venv/bin/python scripts/backfill_vault_titles.py --db data/slavik.db --reset-stale-vecs --dry-run
```

Сверьте идентификаторы и количество кандидатов. Скрипт ищет фото с вычисленным визуальным названием, совпадающим текстом индекса и непустым вектором. Без исторического отпечатка вектора выборка может включать уже пересчитанные записи. Если область выбрана верно, после резервной копии замените `--dry-run` на `--apply`. Операция сбрасывает `vec` и `dim` при совпадении проверенных полей. Новые эмбеддинги предстоит построить отдельно. Обычный режим переименования проверяет прежний заголовок и при изменении текста сбрасывает вектор вместе с обновлением FTS.

### Особые тесты-стражи, о которых важно знать перед правками
1. **`tests/test_audit_fixes.py::test_h1_static_ast_signatures` (`#L69-L145`):** парсит AST всех модулей `slavik_bot/*.py` и проверяет каждый вызов `self.<method>()` (с учётом MRO миксинов) и межмодульные вызовы по **20 атрибутам** (`db`, `llm`, `sender`, `art`, `quotas`, `memory`, `sandbox`, `living`, `commands`, `fish`, `settings`, `bot`, `media_gate`, `vec_mem`, `games`, `skills_forge`, `sticker_pack`, `diag`, `enrichment`, `stream_moments`).
2. **`tests/test_v78_perf_and_timeouts.py::test_v78_raised_timeouts_and_config_defaults` (`#L33-L51`):** проверяет числовые таймауты (`DEFAULT_EXEC_TIMEOUT_SEC == 150.0`, `RPC_EXTRA_BUDGET_SEC == 540.0`, `MAX_TURN_WALL_SEC == 900.0`) и буквальный исходный код `SlavikUserbot._generate_and_send_reply` (`ro_sem`, `video_director=600.0`, `python_repl=420.0`, отсутствие `_match_skill_hint`).
3. **Запуск офлайн-набора:** `PYTHONPATH=. .venv/bin/python -m pytest -q tests/` + **21** детерминированный кейс «Экзамена Славика» (`scripts/run_slavik_exam.py`).

---

## Словарь терминов проекта Slavik Bot

| Термин | Понятное объяснение |
| :--- | :--- |
| **System 1 (`recall_system1`)** | Быстрая локальная «интуиция» Памяти 3.0 (`<= 50 мс`, 0 сетевых вызовов): забирает факты, портреты, открытые петли и стабильный мир чата на каждом ходе. |
| **System 2 (`consolidate_chat_system2`, `MemoryManager`)** | Фоновое осмысление: чистит дубли, строит рёбра графа, пересчитывает нагрев ситуаций, извлекает факты и обновляет портреты. |
| **Eq. 1 — Конформный допуск** | Статистический порог (`p <= 0.005`) по калибровке «нулевых» запросов, гарантирующий «честный ноль» (ноль мусора в памяти на посторонний вопрос). |
| **Eq. 2 — Max-Path Beam (Anti-Hub-Bleed)** | 2-шаговый обход ассоциативного графа с делением на `sqrt(степень_узла)`, чтобы популярный узел-хаб не подтягивал в ответ десятки чужих фактов. |
| **Eq. 3 — Би-темпоральный нагрев и гистерезис** | Затухание актуальности ситуаций (`active -> cooling -> archived`) с потолком периода полураспада (анти-бессмертие). |
| **Eq. 4 — Решётка авторитета** | Иерархия источников истины (`0` шутка .. `4` админ-политика) для атомарного разрешения конфликтов по одному слоту. |
| **Eq. 5 — Федерация чатов** | 1-шаговый обмен памятью между родственными группами с общими активными участниками (`overlap >= 50%`, `jaccard >= 15%`), строго запрещённый для ЛС. |
| **KV-Cache (Prompt Caching)** | Механизм провайдера OpenCode Go, кэширующий неизменный префикс промпта (`static_sys` + `stable_world` + история окна) для ускорения и удешевления ответов. |
| **Decision-1 (`gemini-decision-1`)** | Быстрый классификатор SystemOne, возвращающий калиброванные вероятности `noul` (`0..1`) для вклинивания в чат, скоринга чанков и проверки безопасности картинок. |
| **RefEngine 2.0 и `CAPTION_ONLY_TRAP`** | Движок пиксельной проверки референсов по контактному листу; `CAPTION_ONLY_TRAP` — ловушка, когда искомый текст есть только в подписи Telegram, а не на самой картинке. |
| **MediaEgressGate и `fail-closed`** | Единый шлюз безопасности исходящих медиа; `fail-closed` означает, что при любой ошибке проверки или декодирования файл **блокируется**, а не пропускается. |
| **Perceptual `dHash`** | 64-битный «визуальный отпечаток» статичной картинки (расстояние Хэмминга `<= 4`), позволяющий мгновенно узнавать уже проверенный мем даже после ресайза. |
| **AntiBanSender** | Глобальная сериализованная очередь отправки в Telegram (14 сообщ./мин, пауза 1.5с между чатами, `typing`, обработка `FloodWaitError`). |
| **TurnLedger и `res#N`** | Журнал хода в `harness.py` (все чтения/записи/отправки) и компактные хэндлы `res#1`, `res#2` для сжатых длинных выводов инструментов. |
| **IP pinning (`netguard.py`)** | Техника anti-SSRF: отправка HTTP-запроса напрямую на заранее проверенный публичный IP с сохранением `Host` и TLS SNI против DNS-rebinding атак. |
| **Skills Forge** | Система черновиков `skill_drafts`, превращающая сложные успешные Python-решения в одобряемые владельцем рецепты `skills/*.md`. |
| **Slavik Index, Runtime Index и Watermark** | Композитный индекс (`overall_index`, с v9.2 — `50/50` сплав рантайма и ИИ-Экзаменатора), чистый рантайм-балл 6 подсистем (`runtime_index`) и отметка `to_trace_id` последнего ревью ИИ-Экзаменатора (Antigravity). |
| **Полигон Omni AI (`omni_polygon.py`)** | 24-кейсовый живой испытательный стенд (10 Tier A прямых исторических регрессий, 7 Tier B ловушек-аналогов, 7 Tier C новых сложных задач), который прогоняется в тестовом чате Omni AI и оценивается главным ИИ-Экзаменатором без штрафов за сарказм и характер. |
| **Shadow Branch Benchmark и Матрица регрессий (`shadow_bench/`)** | Герметичная тестовая ветка-клон боевой БД и песочницы (TTL 24ч), позволяющая гонять **229 задач** (74 регрессии, 58 полевых Golden-испытаний, 10 аналогов, 28 новых, 43 косвенных тула по 11 группам, 16 Omni-Gauntlet v2 · 100% покрытие **52/52** тулов) в тихом режиме без следов в реальной памяти и Telegram. |
| **StreamMoments (`stream_moments.py`)** | Хостовый индексатор и нарезатор моментов из длинных видео/стримов (`yt-dlp` + `ffmpeg` + 600с STT-срезы) с SSRF-защитой, изоляцией `chat_id` и 1.5 ГБ LRU-кэшем. |
| **TurnAlbum (`album_batch.py`)** | Координатор, объединяющий до 6 фоновых артов и веб-картинок одного хода в единый нативный Telegram-альбом с защитой от гонки double-send. |
| **«Скорострел» и `strict_hard_limits`** | Анти-флуд ограничение параллельных запросов от одного участника (`2` / `4` для Embro) и жёсткий режим чата без VIP-множителей с учётом сообщений владельца в бюджете чата. |

---

## Связи с другими страницами

- [Быстрый старт и карта документации](../quickstart.md)
- [Глобальная архитектура и карта подсистем](../architecture/system-map.md)
- [Инструменты агента, Docker-песочница и навыки](../mechanisms/tools-sandbox-and-skills.md)
- [Телеметрия, биллинг моделей, «Экзамен Славика» и ИИ-Оценщик](../mechanisms/observability-exams-and-ai-reviewer.md)
- [Техдолг, риски и дорожная карта](../governance/tech-debt-risks-and-roadmap.md)

---

## Подтверждённые факты, наблюдения и рекомендации

### Подтверждённые факты
- Все секретные значения конфигурируются исключительно через `.env` и не вшиты в `config.py`.
- `sandbox_image/Dockerfile.v5` запускает контейнер под непривилегированным пользователем `sandbox` (`uid 10001`), а `scripts/build_sandbox.sh` обеспечивает единую воспроизводимую сборку всех 3 слоёв.
- `scripts/bootstrap_v50_portraits.py` архивирован в `scripts/archive/bootstrap_v50_portraits.py`, а в `AGENTS.md#L18-L41` зафиксированы 10 статей Конституции Славика и 6 правил операционного регламента.
- В `tests/` собрано **133 файла `test_*.py`** (700+ тестов), включая статический AST-валидатор `test_h1_static_ast_signatures`, `test_v78_perf_and_timeouts.py`, `test_v93_shadow_bench.py`, `test_peak8.py`, `test_browser.py`, `test_free_web_search.py`, `test_dec14_mega_upgrade.py` и `test_duet_glm_art_browser_agent.py`.

### Наблюдения и техдолг
- `sandbox_image/` сохраняет историческое деление на 3 Dockerfile (`Dockerfile`, `Dockerfile.extend`, `Dockerfile.v5`), но порядок сборки теперь жёстко закреплён в `scripts/build_sandbox.sh`.

### Рекомендации
- Перед каждым релизом прогонять офлайн-набор `pytest` и `python3 scripts/run_slavik_exam.py --save`, а при обновлении зависимостей песочницы собирать образ строго через `bash scripts/build_sandbox.sh`.
