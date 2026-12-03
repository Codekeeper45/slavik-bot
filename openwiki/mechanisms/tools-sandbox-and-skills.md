---
type: "Механизм"
title: "Инструменты агента, Docker-песочница и навыки (Skills Forge)"
description: "Архитектура ToolExecutor (45 инструментов в tool_domains/schemas.py, локальный chat_analytics, SQLite-first + Delta Backfill, read-only параллелизм, кэш и защита от дублей, res#N сжатие), изолированная Docker-песочница Python с JSON-RPC мостом и поддержкой container_prefix для shadow-веток, Skills Forge, игры чата, разбор ссылок, Pinterest, видео-мемы и SSRF-защита netguard."
tags:
  - tools
  - sandbox
  - docker
  - skills-forge
  - ssrf
  - games
verified:
  - by: openwiki/0.9.0
    at: 2026-12-03T15:16:21.767Z
sources:
  - id: openwiki-source-8403c7daf208164e60a83afc
    resource: repo://slavik_bot/games.py
  - id: openwiki-source-48405c1f28eb76331e89340b
    resource: repo://slavik_bot/link_digest.py
  - id: openwiki-source-652627c70f8888a9e8f94afd
    resource: repo://slavik_bot/netguard.py
  - id: openwiki-source-211a201b34278c8abcbd25f0
    resource: repo://slavik_bot/pinterest.py
  - id: openwiki-source-8372b41612c87ae7b7b48d22
    resource: repo://slavik_bot/sandbox_repl.py
  - id: openwiki-source-fd23a0d85dfac9153b640bcc
    resource: repo://slavik_bot/sandbox_worker.py
  - id: openwiki-source-e54de1a7d31f9d6882136a03
    resource: repo://slavik_bot/skills_forge.py
  - id: openwiki-source-8c544461a81ca9bd1807198a
    resource: repo://slavik_bot/tool_domains/analytics.py
  - id: openwiki-source-cc53dd4c12905bfddec161cd
    resource: repo://slavik_bot/tool_domains/memory_agency.py
  - id: openwiki-source-42cc6cf7bb992f8f790da12a
    resource: repo://slavik_bot/tool_domains/schemas.py
  - id: openwiki-source-d2fee580b7705edc07a28094
    resource: repo://slavik_bot/tools.py
  - id: openwiki-source-c6b16d56f0d0fd0a20840f26
    resource: repo://slavik_bot/video_meme.py
generated: { by: "antigravity", at: "2026-12-03T15:16:21.767Z" }
---

# Инструменты агента, Docker-песочница и навыки

> **Аналогия:** представь мастерскую с двумя зонами. В **первой зоне (`ToolExecutor` + `tool_domains/`)** лежат 45 готовых специализированных инструментов: быстрая локальная аналитика чата `chat_analytics`, поиск по истории, память, веб, Pinterest, игры, напоминания, голос, арты. Безопасные измерительные приборы (read-only) мастер может использовать **сразу шестью руками параллельно**, а режущие/отправляющие (mutating) — строго по очереди. Во **второй зоне (`SandboxManager` + Docker)** стоит герметичный перчаточный бокс для Python (`--network=none`, `--read-only`, `1024 МБ RAM`, `2 CPU`): внутри нет ни интернета, ни секретов, но через защищённый шлюз JSON-RPC код может попросить хост скачать данные, сгенерировать картинку или отправить готовый график в Telegram. А если мастер изобрёл сложный удачный рецепт — **Кузница навыков (`SkillsForge`)** предлагает сохранить его в папку `/skills/*.md` для будущих задач.

---

## Поток выполнения инструментов и мост с Docker-песочницей

```mermaid
flowchart TB
    LLM["Ответ LLM с tool_calls"] --> SPLIT{"ToolExecutor.is_read_only_call()"}
    SPLIT -->|"read-only (поиск, чтение, память)"| PAR["Параллельный батч (asyncio.Semaphore(6))"]
    SPLIT -->|"mutating (отправка, запись, python_repl, арт)"| SEQ["Строго последовательное выполнение"]

    PAR --> HOOKS["BeforeToolRegistry (например, Read-Before-Write для memory_change)"]
    SEQ --> HOOKS

    HOOKS --> CACHE{"Кэш хода tool_cache (анти-дубль)"}
    CACHE -->|"hit read-only"| RET_RO["Возврат кэша (0 повторного IO)"]
    CACHE -->|"hit mutating"| RET_DUP["Стоп-сообщение: уже выполнено в этом ходе"]
    CACHE -->|"miss"| SCRATCH["begin_call_scratch() (ContextVar) → _execute_inner()"]

    SCRATCH -->|"обычные тулы"| HOST_SUB["Подсистемы хоста (DB, Memory, Web/NetGuard, Art, Games, Video)"]
    SCRATCH -->|"python_repl"| DOCKER["Docker контейнер slavik-sandbox:v5 (--network=none, --read-only, 1024MB, 2 CPU)"]

    DOCKER <-->|"stdio JSON-RPC (частные fd 0/1, макс. 80 RPC)"| RPC["Host Capability Bridge (web_search, vision, generate_image, tg_history, send_file...)"]
    RPC --> NET["netguard.safe_get() (SSRF-фильтр + IP pinning)"]

    HOST_SUB --> OUT["ToolOutcome → TurnLedger + сжатие более 2000 симв. в res#N"]
    DOCKER --> OUT
    OUT -->|"если сложный python_repl успех"| FORGE["SkillsForge.maybe_reflect_turn() → черновик в SQLite"]
```

---

## Архитектура `ToolExecutor` (`slavik_bot/tools.py` + `slavik_bot/tool_domains/`)

В v9.0 начата фасадная декомпозиция монолита `tools.py` (сокращён с `9 098` до `7 994` строк при полном сохранении публичных сигнатур `ToolExecutor`):
- **`slavik_bot/tool_domains/schemas.py` (`840` строк):** все **45 объявленных инструментов** (`TOOL_SCHEMAS`, сжаты с `31 437` до **`23 895` символов** — минус 24% префикса на каждом LLM-вызове!).
- **`slavik_bot/tool_domains/analytics.py` (`488` строк):** быстрый read-only инструмент **`chat_analytics`** (`run_chat_analytics`) — работает в **любых** чатах (включая `sandbox_owner_only=1`), делает **0 Telegram RPC** (`< 200 мс` по локальной SQLite), считает обзор чата, профиль конкретного участника, граф реплаев, почасовой/дневной ритм (в v9.4 добавлены готовые рейтинги `night_owls_00_05`, `early_birds_06_11` и поля `night_msgs_00_05` / `night_pct` / `peak_hour` на каждого автора прямо в `chat_overview` за **1 вызов**!), топ слов и точный подсчёт `terms` с границами слов (корректно разделяя, например, *«Гемма»* и *«Гемини»*).
- **`slavik_bot/tool_domains/memory_agency.py` (`265` строк):** вынесенный обработчик `handle_memory_tool()` для `recall`, `memory_open`, `remember`, `memory_change` (включая `op="merge"` и `op="resolve_loop"`) и `forget_me`.

| Категория | Инструменты в `TOOL_SCHEMAS` (45) | Особенности |
| :--- | :--- | :--- |
| **Вычисления и длинные выводы** | `python_repl`, `get_tool_result`, `propose_skill` | Изолированный IPython, чтение сжатых `res#N`, создание черновика навыка |
| **История и аналитика чата** | `chat_analytics`, `chat_topics`, `chat_read_history`, `chat_search`, `count_mentions`, `chat_read_context`, `chat_inspect_image`, `chat_ant_search`, `get_chat_digest`, `hybrid_search` | Локальный `chat_analytics` (0 RPC) + **SQLite-first + Delta Backfill** в `_fetch_tg_history` (`tools.py:2705`, при свежем хвосте `>= 50` записей докачивается только непокрытый старый хвост + локальный `sender` fast-path) + `chat_inspect_image` с явным `media_id` (и авто-разрешением ID из `media_vault`) + условный промпт для графиков |
| **Память 3.0 и приватность** | `recall`, `memory_open`, `remember`, `memory_change`, `forget_me` | Вынесено в `tool_domains/memory_agency.py`; `memory_change(op='supersede'|'merge')` защищён `BeforeTool` Read-Before-Write (поддерживает 1-step правку по `prompt_shown_refs`) |
| **Веб, ссылки и Pinterest** | `web_search`, `web_extract`, `web_crawl`, `web_map`, `web_image_search`, `pinterest`, `web_inspect_image`, `send_web_image`, `web_digest_link`, `fetch_url` | Tavily API + SSRF-защищённый `safe_get` + fail-closed проверка изображений перед отправкой; в v9.5 закреплена цепочка доставки канон-рефов (`web_image_search(prefer_canon=True) → web_inspect_image → send_web_image`) и ранний анти-цикл nudge на `>= 3` веб-поисках в ходе (`tools.py:7816-7829`) |
| **Арт, стикеры, видео и голос** | `generate_art`, `generate_sticker_set`, `find_chat_references`, `send_voice`, `voice_settings`, `media_vault`, `send_sticker`, `sticker_pack`, `video_to_meme` | Фоновые арт-задачи, RefEngine 2.0 с pre-flight проверкой квоты `peek_art_remaining()`, голоса Fish/Gemini, веб-стикеры и видео-мемы |
| **Коммуникация, игры и управление** | `react_to_message`, `reply_to_message`, `chat_update`, `delete_my_message`, `check_my_quota`, `manage_self_settings`, `reminders`, `chat_game` | Направленные реплаи, промежуточные статусы (макс. 1 в `strict_hard_limits` чатах), игры чата, напоминания UTC+5, админ-настройки строго для Owner |

### Ключевые инварианты `ToolExecutor.execute_outcome()` (`tools.py:6113-6305`)
1. **Чёткая граница read-only vs mutating (`is_read_only_call`):** для мульти-экшен инструментов (`voice_settings`, `media_vault`, `sticker_pack`, `reminders`, `chat_game`, `manage_self_settings`) классификация зависит от `args["action"]` (например, `media_vault(action="list")` — read-only, а `send`/`save` — mutating).
2. **Анти-дубль и инвалидация кэша:** кэш хода (`ctx.tool_cache`) хранит успешные результаты по ключу `name:sorted_json(args)`. Повторный read-only вызов отдаётся из кэша; повторный mutating вызов не выполняется, а возвращает предупреждение. При любом мутирующем вызове все `__ro__:` записи кэша сбрасываются, а **ошибки и отказы никогда не кэшируются**.
3. **Изоляция параллельных вызовов:** `begin_call_scratch()` (`harness.py`) заводит отдельный `_CallScratch` в `ContextVar`, чтобы параллельные вызовы под `asyncio.gather` не перезаписывали `ok`, `raw_out` и `side_effects` друг друга.
4. **Детектор скрытых ошибок и честность:** если ответ начинается с `Ошибка`, `ОТКАЗ`, `СТОП —`, `STDERR:`, содержит `Traceback` или `"ok": false`, вызов помечается `ok=False`, а к мутирующему отказу дописывается жёсткое напоминание не врать пользователю о выполнении.
5. **Хэндлы `res#N`:** выводы длиннее `2 000` символов сохраняются целиком в `ctx.tool_results["res#N"]`, а в контекст LLM попадает компактное превью; при необходимости агент дочитывает нужный фрагмент через `get_tool_result(handle="res#N")`.

---

## Изолированная Docker-песочница Python (`sandbox_repl.py`, `sandbox_worker.py`)

### Параметры безопасности и квоты контейнера (`slavik_bot/sandbox_repl.py:24-39, 276-302`)
Для каждого `(chat_id, is_owner)` поднимается собственный долгоживущий контейнер `slavik-sandbox:v5` (переменные IPython и файлы `/workspace` сохраняются между вызовами и убираются сборщиком `reap_idle()` после `IDLE_TTL_SEC = 1800с` простоя):
- **Сеть и права:** `--network=none`, `--read-only`, `--cap-drop=ALL`, `--security-opt=no-new-privileges`.
- **Ресурсы:** `RAM 1024 МБ` (без swap: `--memory-swap=1024m`), `2.0 CPU`, `--pids-limit=96`, `--tmpfs /tmp:rw,noexec,nosuid,size=256m`, `ulimit fsize=100 МБ`, `nofile=512`, `core=0`.
- **Диск и рабочая зона:** `data/sandbox/chat_<id>` (и отдельный `chat_<id>_owner` для владельца, которому дополнительно монтируется общий каталог чата `/chat_workspace:ro` только для чтения); квоты `/workspace`: `250 МБ` и `500` файлов. Папка `skills/` монтируется в `/skills:ro`.
- **Таймауты и RPC-бюджет:** `DEFAULT_EXEC_TIMEOUT_SEC = 150.0с` на вычисления + `RPC_EXTRA_BUDGET_SEC = 360.0с` на хост-RPC (итого до 420с внешний таймаут хода), максимум `MAX_RPC_PER_EXEC = 80` RPC за один запуск.
- **Гигиена протокола (`sandbox_worker.py:32-58`):** канал JSON-RPC переводится на приватные дубликаты `fd 0/1` (`os.dup`), а штатный `fd 1` перенаправляется в `stderr` (который хост непрерывно дренирует в `_drain_stderr()`, чтобы `ffmpeg` не забил 64 КБ пайп). Вывод пользователя ограничен `CappedIO` (`12 000` симв. stdout, `4 000` stderr).
- **Предзагруженный SDK (`SlavikSandboxAPI`):** внутри IPython доступен объект `slavik` с методами `generate_image`, `vision`/`inspect_image`, `llm`, `web_search`, `tavily_api`, `web_image_search`, `pinterest_search`, `pinterest_board`, `clean_plot_label` (чистка никнеймов по реальной таблице глифов `DejaVuSans.ttf`, чтобы `matplotlib` не выдавал квадратики и предупреждения о глифах), чтение истории Telegram, отправка файлов и др.

---

## Кузница навыков (`slavik_bot/skills_forge.py` + `skills/*.md`)

- В папке `skills/` хранится **19 Markdown-рецептов** (9 встроенных базовых в `_BUILTIN_SKILL_SLUGS` и 10 специализированных, например `chat_leader_race_gif.md`, `cover_text_replacement_ocr.md`, `html_canvas_mini_game.md`, `memory_recall.md`).
- **Как рождается новый навык:**
  1. Явно — агент вызывает `propose_skill`.
  2. Автоматически — после завершения хода `SkillsForge.should_reflect_turn()` проверяет критерии сложности (успешный `python_repl >= 120` симв. + `>= 3` шагов тулов, ИЛИ `>= 2` итераций Python, ИЛИ богатый скрипт `>= 380` симв. с библиотеками из `_RICH_RECIPE_MARKERS`: `matplotlib`, `PIL`, `ffmpeg`, `pandas` и др.). При срабатывании фоновый рефлектор создаёт черновик в таблице `skill_drafts` (с защитой от утечки секретов `_SECRET_RE` и кулдауном 600с).
- **Модерация владельцем:** черновики **не попадают** в продакшен автоматически — Owner одобряет (`approve_draft`, запись в `skills/<slug>.md` с защитой от path traversal) или отклоняет их в Web Panel.
- **Автоподсказка:** одобренные кастомные навыки индексируются в памяти с TTL 30с и подсказываются агенту через `match_approved_custom_skill()`, если в запросе совпало `>= 2` значимых токена.

---

## Вспомогательные модули инструментов

| Модуль | Назначение и ключевые детали |
| :--- | :--- |
| **`slavik_bot/netguard.py`** | **4-слойная SSRF-защита** для всех исходящих HTTP-запросов: (1) статическая проверка (`http/https`, без userinfo, разрешены только порты `80/443/8080/8443`, блок `localhost`/`.local`/`.ts.net`/приватных и нестандартных IPv4 вроде `2130706433` и IPv6 NAT64/mapped); (2) DNS-проверка всех резолвнутых IP; (3) **IP pinning** (запрос идёт напрямую на проверенный IP с исходным `Host` и `sni_hostname`, закрывая DNS-rebinding TOCTOU); (4) ручная перепроверка каждого редиректа (до 4), `Accept-Encoding: identity` против zip-бомб и потоковый лимит `max_bytes`. |
| **`slavik_bot/games.py`** | **`ChatGameManager`** с состоянием в SQLite и лидербордом для 4 игр: `danetki` (данетки), `spy` (шпион с ролями и голосованием), `quiz` (викторина на баллы) и `crop_guess` (поэтапное раскрытие картинки из Медиа-сейфа `36% -> 60% -> 84% -> 100%` через Pillow). |
| **`slavik_bot/link_digest.py`** | Разбор ссылок по типу: субтитры YouTube (`youtube_transcript_api` в `to_thread`), метаданные и README GitHub, текст PDF (`pypdf`, до 35 стр. / 28 000 симв.) или статья через `safe_get` / Tavily → 5 тезисов и вердикт. |
| **`slavik_bot/pinterest.py`** | Публичный поиск пинов (без API-ключа/OAuth, через `BaseSearchResource` с кэшем 15 мин), чтение досок через RSS (`/<user>/<board>.rss` + HTML fallback) и разбор `pin.it` / `pinterest.com/pin/<id>/` с хост-пиннингом и Layer-1 NSFW-фильтром. |
| **`slavik_bot/video_meme.py`** | Конвертация видео и «кружков» в субтитрованные GIF (`<= 6 МБ`, `palettegen`) и нативные Telegram WEBM видео-стикеры (`libvpx-vp9`, `<= 512px`, `<= 2.95с`, `<= 256 КБ`). Субтитры рендерятся через Pillow с кириллическим жирным шрифтом и обводкой (без багов экранирования `ffmpeg drawtext`). |

---

## Последствия изменений в `tools.py` и песочнице

> [!WARNING]
> 1. **Контракт `is_read_only_call` (`tools.py:6113`):** добавление мутирующего инструмента в список read-only сломает последовательность побочных эффектов (двойные отправки, гонки записей) и уронит кейс #11 «Экзамена Славика» (`tools_readonly_safety`).
> 2. **Таймауты песочницы:** значения `DEFAULT_EXEC_TIMEOUT_SEC = 150.0`, `RPC_EXTRA_BUDGET_SEC = 360.0` и `MAX_RPC_PER_EXEC = 80` напрямую проверяются в `tests/test_v78_perf_and_timeouts.py:34-36`.
> 3. **Защита от ReDoS в регэксп-валидаторе:** `_validate_safe_regex` (`tools.py:1822`) ограничивает длину до 80 символов, запрещает вложенные квантификаторы, backreferences, смежные неограниченные wildcards (`_REDOS_ADJACENT_WILDCARD_RE`, например `.*.*` / `.+.+`) и допускает до 3 разделённых неограниченных квантификаторов (`tests/test_search_and_avatars.py::test_exact_and_regex` и `tests/test_v89_openwiki_p1_fixes.py`).
> 4. **Обход `netguard.safe_get`:** любой прямой вызов `httpx.get(user_url)` в обход `netguard.py` открывает SSRF на локальные сервисы Кубика (`CliProxy` на `127.0.0.1:8317`, `Tailscale` `100.64.0.0/10`, Web Panel).

---

## Связи с другими подсистемами

| Связанная страница | Характер связи |
| :--- | :--- |
| [Жизненный цикл сообщения и хода агента](./telegram-turn-lifecycle.md) | Вызывает `ToolExecutor.execute_outcome()`, управляет параллелизмом `Semaphore(6)` и сжатием `res#N`. |
| [Визуальный контур, референсы, арт и модерация](./visual-refs-art-and-safety.md) | Реализует инструменты `generate_art`, `generate_sticker_set`, `find_chat_references`, `sticker_pack` и RPC `generate_image` из песочницы. |
| [Конфигурация, деплой и тесты](../reference/config-deployment-and-tests.md) | Описывает сборку Docker-образа `slavik-sandbox:v5` (`sandbox_image/`) и тесты песочницы/инструментов. |
| [Техдолг, риски и дорожная карта](../governance/tech-debt-risks-and-roadmap.md) | Фиксирует прогресс декомпозиции `tools.py` (с 9 098 до 7 994 строк + пакет `tool_domains/`) и дальнейший план. |
| [Глобальная архитектура и карта подсистем](../architecture/system-map.md) | Показывает место мастерской инструментов и Docker-демона в общей системе. |

---

## Подтверждённые факты, наблюдения и рекомендации

### Подтверждённые факты
- `TOOL_SCHEMAS` в `slavik_bot/tool_domains/schemas.py` содержит ровно **45 инструментов** (~23.9 КБ после сжатия описаний v9.0, реэкспортируется в `slavik_bot/tools.py`).
- `chat_analytics` (`slavik_bot/tool_domains/analytics.py`) работает без Docker и Telegram RPC поверх локальной SQLite, доступен во всех чатах (включая `sandbox_owner_only=1`).
- Docker-песочница запускает образ `slavik-sandbox:v5` с `--network=none`, `--read-only`, `--cap-drop=ALL`, `1024 МБ` RAM, `2.0 CPU` и `--pids-limit=96`, а для владельца и остальных участников чата держит раздельные каталоги `chat_<id>_owner` и `chat_<id>`.
- `netguard.safe_get()` применяет IP pinning и `Accept-Encoding: identity` на каждом шаге редиректа.

### Наблюдения и техдолг
- После выноса `tool_domains/{schemas,analytics,memory_agency}.py` размер `slavik_bot/tools.py` снизился с 9 098 до **7 994 строк**, однако он и `slavik_bot/sandbox_worker.py` (1 924 строки) всё ещё остаются крупнейшими модулями кодовой базы.
- При старте `SandboxManager.cleanup_orphans()` вычищает зависшие контейнеры с префиксом `slavik-repl-`, но если Docker-демон временно недоступен, `python_repl` возвращает ошибку до восстановления демона.

### Рекомендации
- Любой новый сетевой инструмент обязан ходить только через `netguard.safe_get()` и `is_unsafe_web_query_or_url()` / `MediaEgressGate`.
- При планировании декомпозиции `tools.py` начинать с вынесения чистых групп обработчиков (веб-инструменты, поиск по истории чата, медиа/голос) за фасад `ToolExecutor`, сохраняя все публичные сигнатуры для AST-теста.
