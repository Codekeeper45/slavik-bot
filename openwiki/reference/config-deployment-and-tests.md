---
type: "Справочник"
title: "Конфигурация, деплой, CLI-утилиты и тестовая база"
description: "Уровень 4: переменные окружения Settings (без секретов), карта директорий (вкл. slavik_bot/shadow_bench/ и benchmarks/cases/), слои Docker-образов песочницы, CLI-скрипты (вкл. run_shadow_bench.py и run_omni_polygon.py), тестовая база с жёсткими контрактами и словарь терминов Slavik Bot."
tags:
  - reference
  - config
  - docker
  - tests
  - glossary
  - cli
verified:
  - by: openwiki/0.9.0
    at: 2026-12-03T15:16:21.767Z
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
  - id: openwiki-source-e5b6557618c62224deda4b4d
    resource: repo://scripts/auth_telegram.py
  - id: openwiki-source-98102ef5b50e11199f5ff580
    resource: repo://scripts/build_sandbox.sh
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
  - id: openwiki-source-df076c588ed1528ddb543772
    resource: repo://tests/test_audit_fixes.py
  - id: openwiki-source-3e993daaf7d98d86822a2391
    resource: repo://tests/test_v78_perf_and_timeouts.py
  - id: openwiki-source-91ef6cbe0f5e5febb9d6c118
    resource: repo://tests/test_v88_metrics_exams_and_reviewer.py
  - id: openwiki-source-54dfed9a2a1a6265c6d787b2
    resource: repo://tests/test_v89_openwiki_p1_fixes.py
  - id: openwiki-source-498f2316aad080cb291fdedd
    resource: repo://tests/test_v90_root_cause_upgrades.py
  - id: openwiki-source-79178aca217342780a390a85
    resource: repo://tests/test_v93_shadow_bench.py
generated: { by: "antigravity", at: "2026-12-03T15:16:21.767Z" }
---

# Конфигурация, структура репозитория, тесты и словарь терминов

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
| `OPENCODE_GO_API_KEY` | `opencode_go_api_key` | `""` | Ключ OpenCode Go (чат, Decision-1, эмбеддинги; секрет) |
| `CLIPROXY_BASE_URL` | `cliproxy_base_url` | `"http://127.0.0.1:8317/v1"` | Локальный CliProxy для GPT/Gemini/Image/Grok |
| `CLIPROXY_API_KEY` | `cliproxy_api_key` | `""` | Ключ локального CliProxy (секрет) |
| `FISH_AUDIO_API_KEY` | `fish_audio_api_key` | `""` | Ключ Fish Audio TTS и каталога голосов (секрет) |
| `FISH_AUDIO_MODEL` | `fish_audio_model` | `"s2.1-pro-free"` | Модель синтеза Fish Audio |
| `GOOGLE_GENAI_API_KEYS` / `GOOGLE_GENAI_API_KEY` | `google_genai_api_keys` | `()` | Список ключей Google GenAI через запятую для ротации Gemini TTS/STT (секрет) |
| `GEMINI_TTS_MODEL` | `gemini_tts_model` | `"gemini-3.8-flash-tts"` | Первичная модель Gemini TTS |
| `TAVILY_API_KEY` | `tavily_api_key` | `""` | Ключ веб-поиска и новостей Tavily (секрет) |
| `WEB_HOST` / `WEB_PORT` | `web_host`, `web_port` | `100.85.202.124` / `8790` | Адрес Tailscale и порт Slavik Control Panel |
| `WEB_PANEL_TOKEN` | `web_panel_token` | `""` | Мастер-токен входа в веб-панель (секрет) |
| `SLAVIK_VERSION` *(в `telemetry.py`)* | — | короткий `git rev-parse --short HEAD` | Штамп версии в трейсах, снапшотах и экзаменах |

### Ключевые встроенные константы `Settings` (`config.py:53-68`)
- **Модели по умолчанию:** чат и aux — `opencode-go/deepseek-v4.1-flash`, STT — `gemini-3.8-flash`, арт — `gpt-image-2.6`, TTS — `fish` (`6ada82e315e648b6a30a2e2210844cbf`, «Дерзкий Парень»), `default_reasoning_effort = "low"`.
- **Антибан и буферы:** `global_max_msgs_per_min = 14`, `min_cross_chat_gap_sec = 1.5`, `max_burst_messages = 3`, `live_context_char_budget = 28000`, `max_stored_msgs_per_chat = 25000`.
- **Локальные пути:** `session_path = data/slavik`, `db_path = data/slavik.db`, `cache_dir = data/cache`.

---

## Карта файлов и директорий репозитория

| Директория / файл | Назначение |
| :--- | :--- |
| `slavik_bot/` | Основной пакет Python: точка входа (`main.py`), клиент Telegram (`tg_client.py`), LLM/голос (`llm.py`, `gemini_tts.py`, `fish_voice.py`, `persona.py`), Память 3.0 (`memory_engine/`, `memory.py`, `vector_memory.py`, `living_engine.py`), инструменты и песочница (`tools.py`, `tool_domains/{schemas,analytics,memory_agency}.py`, `sandbox_repl.py`, `sandbox_worker.py`, `skills_forge.py`, `netguard.py`, `games.py`, `link_digest.py`, `pinterest.py`, `video_meme.py`), визуал (`ref_engine.py`, `art_pipeline.py`, `media_gate.py`, `media_utils.py`, `sticker_pack.py`), квоты (`quotas.py`), отправка (`burst_sender.py`, `typos.py`, `prompt_assembler.py`, `harness.py`), наблюдаемость, честный скоринг и полигоны (`telemetry.py`, `pricing.py`, `telemetry_analytics.py`, `evolution_scoring.py`, `benchmark_suite.py`, `omni_polygon.py`, `shadow_bench/{branch,mocks,suite,runner,job_manager}.py`, `diagnostics.py`, `time_parser.py`), веб-панель (`web_panel.py`, `web_ui.html`, `panel/routers/*`, `static/panel/*`). |
| `benchmarks/cases/` | Расширяемый JSON-каталог **154 кейсов** Shadow Branch бенчмарка (`tier_a_regressions.json`: 16, `field_trials_golden.json`: 58 реальных полевых испытаний Tier F, `tier_b_transfer.json`: 10, `tier_c_frontier.json`: 28 новых, `implicit_tools.json`: 42 по 11 группам инструментов · 100% покрытие всех 45/45 тулов). |
| `skills/` | **19 Markdown-рецептов** (9 встроенных + 10 специализированных/одобренных); монтируется в Docker-песочницу как `/skills:ro`. |
| `sandbox_image/` | 3 Dockerfile для многослойного образа `slavik-sandbox:v5` + единый скрипт сборки `scripts/build_sandbox.sh`. |
| `scripts/` | 7 активных утилит оператора (авторизация Telegram, экзамен, Shadow-бенчмарк `run_shadow_bench.py`, Полигон Omni AI `run_omni_polygon.py`, ИИ-оценщик, офлайн-анализ поведения, единая сборка песочницы `build_sandbox.sh`) + `scripts/archive/` для исторических скриптов. |
| `tests/` | **37 тестовых файлов `test_*.py`** (+ 4 скрипта живых прогонов), включая `test_v93_shadow_bench.py`. |
| `PRODUCT.md`, `DESIGN.md` | Спецификация продукта и дизайн-система **Slavik Minimalist Control Surface** (Light Paper / Dark Graphite). |
| `openwiki/`, `AGENTS.md`, `.openwikiignore` | Живая база знаний OpenWiki и **Конституция разработки Slavik Bot** (`AGENTS.md:18-38`: 6 законов против туннельных костылей и правила поддержки OpenWiki). |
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
| `scripts/run_shadow_bench.py` | CLI 154-кейсового **Shadow Branch Benchmark Engine** (тихий прогон в 9 реальных чатах без следов в проде): `list`, `run --suite smoke\|regressions\|field\|implicit\|frontier\|full --media-mode mock\|real --replay-mode case\|both\|at_msg_id\|at_tip --save`, `diff --run <id>`, `branches`, `cleanup`, `promote-trace --trace-id <id>`, `overlay-examiner --run-id <id> --file ...`. |
| `scripts/ai_review_cli.py` | Замкнутый цикл ИИ-Оценщика Antigravity: `status`, `pack [--format md|json]`, `submit --file review.json`, `snapshot --note ...`. |
| `scripts/analyze_behavior.py` | Офлайн-отчёт по поведению Славика из `slavik.db` + `slavik_events.jsonl` (вкл. `.gz`): `--hours 24`, `--chat-id ...` или разбор одного `--turn-id ...`. |
| `scripts/build_sandbox.sh` | Воспроизводимая однокомандная сборка всех слоёв Docker-образа `slavik-sandbox:v5` (есть режим `--dry-run`). |
| `scripts/archive/bootstrap_v50_portraits.py` | **Архивный одноразовый скрипт v5.0** — перенесён в `scripts/archive/`; обращался к legacy `db.add_experience` без `MemoryEngine` (в Памяти 3.0 не используется). |

---

## Тестовая база и жёсткие архитектурные контракты (`tests/`)

В `tests/` собраны **36 файлов `test_*.py`** (+ 4 скрипта живых прогонов), покрывающих эволюцию бота от v2 до v9.2: математику Памяти 3.0 (`test_v55_memory3_math.py`, `test_v60_federation_and_window.py`, `test_v60_graph_dense.py`), Панель v2 (`test_v55_panel_v2.py`, `test_v70_ui_decision_tiers.py`), RefEngine 2.0 (`test_v55_ref_engine2.py`, `test_v83_art_ref_precision.py`), песочницу (`test_v51_harness_sandbox.py`, `test_v79_video_vision_and_container_env.py`), Fish Audio (`test_v81_fish_s21_pro_free.py`), наблюдаемость v8.8 (`test_v87_observability_and_feedback.py`, `test_v88_metrics_exams_and_reviewer.py`), регрессионный пакет P1-фиксов (`test_v89_openwiki_p1_fixes.py`: 18+ `MediaEgressGate`, изоляция кэша `:nsfw=1`, `_validate_safe_regex`, конкурентные записи под `_write_lock` и CSRF `/api/*`) и комплексный пакет v9.0–v9.2 (`test_v90_root_cause_upgrades.py`: честная наблюдаемость, кэш-калибровка `token_burn` и освобождение async-артов от `heavy_tools_short_reply`, прямой STT + circuit breaker, SLA памяти `<50ms`, дедуп/`merge`/`resolve_loop`, `chat_analytics`, SQLite-first + Delta Backfill, `media_id` в `chat_inspect_image`, компактные 45 схем, Examiner-First 5-столповый скоринг, `inspect_codebase_architecture`, 24 кейса Полигона Omni AI и `record_polygon_verdict`).

### Особые тесты-стражи, о которых важно знать перед правками
1. **`tests/test_audit_fixes.py::test_h1_static_ast_signatures` (`lines 30-140`):** парсит AST всех модулей `slavik_bot/*.py` и проверяет, что **каждый** вызов `self.<method>()` и каждый межмодульный вызов по 18 главным атрибутам (`db`, `llm`, `sender`, `art`, `quotas`, `memory`, `sandbox`, `living`, `commands`, `fish`, `settings`, `bot`, `media_gate`, `vec_mem`, `games`, `skills_forge`, `sticker_pack`, `diag`) существует и совпадает по сигнатуре.
2. **`tests/test_v78_perf_and_timeouts.py::test_v78_raised_timeouts_and_config_defaults`:** проверяет числовые таймауты песочницы и хода, а также делает буквальную проверку исходного кода `SlavikUserbot._generate_and_send_reply` через `inspect.getsource()`.
3. **Запуск офлайн-набора:** `.venv/bin/python -m pytest -o asyncio_mode=auto tests/ ...` — **160+ офлайн-тестов** (включая `test_v89_openwiki_p1_fixes.py`, `test_v90_root_cause_upgrades.py` и `test_v93_shadow_bench.py` с проверкой 154 кейсов, 45/45 тулов, герметичности веток, Time-Travel, DB State Diff, 24ч GC, моков, Матрицы регрессий, `check_image_safety` 429→`gpt-6.1-terra` и изоляции квот) + **16/16** детерминированных кейсов «Экзамена Славика» проходят на 100%.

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
| **Shadow Branch Benchmark и Матрица регрессий (`shadow_bench/`)** | Герметичная тестовая ветка-клон боевой БД и песочницы (TTL 24ч), позволяющая гонять 154 задачи (16 регрессий, 58 полевых Golden-испытаний, 10 аналогов, 28 новых и 42 косвенных тула по 11 группам) в тихом режиме в 9 реальных чатах (`at_msg_id` / `at_tip`), ловить `PASS→FAIL` регрессии и оставлять 0 следов в реальной памяти и Telegram. |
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
- `scripts/bootstrap_v50_portraits.py` архивирован в `scripts/archive/bootstrap_v50_portraits.py`, а в `AGENTS.md` зафиксирована Конституция разработки (6 законов против туннельных костылей).
- В `tests/` собраны 36 файлов `test_*.py` (+ 4 скрипта прогонов), включая статический AST-валидатор `test_h1_static_ast_signatures`, `test_v89_openwiki_p1_fixes.py` и `test_v90_root_cause_upgrades.py`.

### Наблюдения и техдолг
- `sandbox_image/` сохраняет историческое деление на 3 Dockerfile (`Dockerfile`, `Dockerfile.extend`, `Dockerfile.v5`), но порядок сборки теперь жёстко закреплён в `scripts/build_sandbox.sh`.

### Рекомендации
- Перед каждым релизом прогонять офлайн-набор `pytest` и `python3 scripts/run_slavik_exam.py --save`, а при обновлении зависимостей песочницы собирать образ строго через `bash scripts/build_sandbox.sh`.
