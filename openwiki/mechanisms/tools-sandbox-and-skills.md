---
type: "Механизм"
title: "Агентные инструменты, Docker-песочница и навыки"
description: "Уровень 3: арсенал из 52 глобальных инструментов + чат-скоуп toster_archive (архив стримов Тостера), CRUD self_note_* в memory_change, модульная архитектура tool_domains/*, защищённый StreamMoments, SandboxWarmPool и навыки."
tags:
  - tools
  - tool-domains
  - primitives
  - chat-info
  - toster-archive
  - stream-moments
  - batching
  - sandbox
  - warm-pool
  - skills
verified:
  - by: openwiki/0.9.0
    at: 2026-12-06T18:56:04.367Z
sources:
  - id: openwiki-source-c4565f3f9c047ed6f5cd77b7
    resource: repo://slavik_bot/clocktower/__init__.py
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
  - id: openwiki-source-dfd9270c3c67733eef9cdb15
    resource: repo://slavik_bot/stream_moments.py
  - id: openwiki-source-8c544461a81ca9bd1807198a
    resource: repo://slavik_bot/tool_domains/analytics.py
  - id: openwiki-source-df37e768100836f89312588f
    resource: repo://slavik_bot/tool_domains/batch_helpers.py
  - id: openwiki-source-62640df9a45a30d950616eae
    resource: repo://slavik_bot/tool_domains/chat_history.py
  - id: openwiki-source-b682f18ea0656935c64dd889
    resource: repo://slavik_bot/tool_domains/chat_info.py
  - id: openwiki-source-2634c28d2e6587b408b02aaa
    resource: repo://slavik_bot/tool_domains/dispatch.py
  - id: openwiki-source-cc53dd4c12905bfddec161cd
    resource: repo://slavik_bot/tool_domains/memory_agency.py
  - id: openwiki-source-6bbdc3fa820fa766b14341f8
    resource: repo://slavik_bot/tool_domains/primitives.py
  - id: openwiki-source-5991afdf43173334a9887ae8
    resource: repo://slavik_bot/tool_domains/sandbox_bridge.py
  - id: openwiki-source-42cc6cf7bb992f8f790da12a
    resource: repo://slavik_bot/tool_domains/schemas.py
  - id: openwiki-source-da826c48c486675b27848930
    resource: repo://slavik_bot/tool_domains/toster_archive.py
  - id: openwiki-source-91dfd3ab435dca4d3713e40c
    resource: repo://slavik_bot/tool_domains/web_dispatch.py
  - id: openwiki-source-4d15b67b693d1461968c638a
    resource: repo://slavik_bot/tool_domains/web_suite.py
  - id: openwiki-source-d2fee580b7705edc07a28094
    resource: repo://slavik_bot/tools.py
  - id: openwiki-source-c6b16d56f0d0fd0a20840f26
    resource: repo://slavik_bot/video_meme.py
generated: { by: "antigravity", at: "2026-12-06T18:56:04.367Z" }
---

# Агентные инструменты (52), батчинг, StreamMoments и песочница

> **Аналогия:** инструменты Славика разложены по 14 компактным доменным секциям `slavik_bot/tool_domains/*` вокруг фасада `ToolExecutor`. Быстрые операции (чтение скиллов, парсинг PDF/DOCX/XLSX/CSV/ZIP, SQL-срезы по чату, живые котировки, опросы, списки участников и групп `chat_info`, батч-осмотр до 6 картинок одним контакт-листом) выполняются напрямую на хосте за миллисекунды без запуска Docker; рядом дежурит прогретый `SandboxWarmPool`, а для длинных стримов и видео подключён защищённый хостовый `StreamMoments`.

---

## 1. Модульная архитектура `ToolExecutor` (`tools.py` + `slavik_bot/tool_domains/*`)

`slavik_bot/tools.py` (**`1 741` строк**) выступает компактным фасадом `ToolExecutor` вне списка монолитов `>2 000` строк:

| Модуль | Строк | Ответственность |
|---|---:|---|
| `slavik_bot/tools.py` | 1 741 | Фасад `ToolExecutor`, `ToolContext`, `_do_chat_members` (до 200 участников с `mention`/`status`/`is_premium`), `_do_react`, `_do_be_quieter`, реэкспорты |
| `tool_domains/schemas.py` | 996 | Байт-стабильные OpenAI-схемы всех **52 глобальных инструментов** (`30 790` симв., ниже лимита `31 100`/`31 500`, префикс `КОГДА:`) |
| `tool_domains/toster_archive.py` | 570 | Чат-скоуп read-only инструмент `toster_archive` (`search`/`read`/`videos`/`stats`) поверх внешней SQLite-БД архива стримов Тостера (`TOSTER_ARCHIVE_DB`, доступен в `TOSTER_ARCHIVE_CHATS` и в ЛС с Owner) |
| `tool_domains/memory_agency.py` | 330 | `recall` (вкл. `lane="lore"` с `self_lore`), батч `memory_open(refs=[...])`, `remember`, `memory_change` (вкл. правку/удаление `self_note_*`), `forget_me` |
| `tool_domains/dispatch.py` | 1 843 | Диспетчер `execute()`, gating `style_consult`, `chat_info`, `generate_art` (`no_refs`, `skip_cooldown`), кэш read-only, `on_write_forbidden` |
| `tool_domains/web_dispatch.py` | 335 | Маршрутизация веб-инструментов и anti-loop nudge при `web_searches_in_turn ≥ 3` |
| `tool_domains/chat_info.py` | 498 | Прямой zero-Docker инструмент `chat_info` (`info` / `members` / `admins` / `user` / `my_chats`), приватный барьер по ЛС, `[Имя](tg://user?id=ID)` |
| `tool_domains/primitives.py` | 1 164 | Ортогональные примитивы: `read_skill`, `inspect_attachment`, `chat_sql`, `live_quote`, `telegram_poll` (`create`/`vote`/`retract`/`list`) |
| `tool_domains/batch_helpers.py` | 894 | Контакт-лист Vision до 6 фото (`build_labeled_contact_sheet`), `resolve_lyrics_for_voice`, `format_art_generation_meta` (вкл. вердикт Visual QA) |
| `tool_domains/chat_history.py` | 1 760 | `_fetch_tg_history`, поиск по чату, `_validate_safe_regex`, `chat_read_context(message_ids=[...])`, `chat_ant_search` (с периодом/датами/топиками + локальным SQLite) |
| `tool_domains/chat_history_digest.py` | 469 | Построение дайджестов с дозагрузкой `history_sync` (`time_budget_sec ≤ 45s`) |
| `tool_domains/web_suite.py` | 1 122 | Батч `web_search(queries=[...])`, `web_image_search`, `web_inspect_image`, `send_web_image(urls=[...])`, `fetch_url` |
| `tool_domains/sandbox_bridge.py` | 1 313 | Мост `python_repl`, RPC хоста (`chat_sql`, `live_quote`, `media_*` StreamMoments, защищённый `send_album` через `MediaEgressGate`) |
| `tool_domains/media_social.py` | 691 | `send_voice`, стикеры, видео-мемы, игры, реакции и `reply_to_message` (с живой проверкой игнор-листа на некэшированных сообщениях) |
| `tool_domains/analytics.py` | 488 | Zero-RPC SQLite `chat_analytics` (топ, `night_owls_00_05`, `early_birds_06_11`, пары реплаев, подсчёт терминов) |
| `tool_domains/_shared.py` | 286 | Общие константы, ReDoS-паттерны (`_REDOS_ADJACENT_WILDCARD_RE`), нормализаторы |

---

## 2. Прямые zero-Docker инструменты и новинки `v10.3` (арсенал **52**)

1. **`chat_info` (`tool_domains/chat_info.py#L42-L498`):** добавлен по итогам инцидента `sharysteam18/1/26955`, чтобы Славик видел списки участников, админов, профили и все группы, где он состоит, **без запуска Docker `python_repl`**:
   - Режимы: `info` (описание, число участников, онлайн, закреп, разделы форума), `members` (до 200 человек с `user_id`, `@username`, статусом, ролью и готовым упоминанием `[Имя](tg://user?id=ID)` для людей без ника), `admins`, `user` (профиль + био + портрет/факты из `MemoryEngine`), `my_chats` (каталог диалогов из БД + живых `iter_dialogs`).
   - **Приватный барьер:** для Owner (`is_owner`) открыты все диалоги, включая ЛС; для остальных участников доступны текущий чат и все группы/супергруппы/каналы, но личные переписки (`dm`) строго скрыты и отклоняются с `ОТКАЗ`.
   - **Честный fallback:** если Telegram скрыл список участников (`ChatAdminRequiredError`), инструмент явно сообщает об этом и подтягивает активных авторов из локального SQLite-архива сообщений.
2. **`style_consult` (`tool_domains/dispatch.py#L29`):** консультация у скрытого режиссёра стиля `StyleCoach` (доступен только при `style_coach_enabled == "1"`, градус ограничен глобальной настройкой Owner).
3. **`read_skill`, `inspect_attachment`, `chat_sql`, `live_quote`, `telegram_poll` (`primitives.py`):** мгновенные хостовые примитивы (включая голосование и отмену голоса в опросах `telegram_poll(action='vote'|'retract'|'list')`, а также строгий read-only `chat_sql` с `set_authorizer`).
4. **Восемь батч-инструментов:** `chat_inspect_image`, `web_inspect_image` (до 6 фото контакт-листом за 1 Vision-вызов), `web_search(queries)`, `web_image_search(queries)`, `fetch_url(urls)`, `chat_read_context(message_ids)`, `send_web_image(urls)` (в `web_suite.py#L452-L495` битые картинки отсеиваются на этапе `album_photo_bytes`, а при отказе альбома Telegram инструмент сам откатывается к поштучной отправке валидных фото без лишних LLM-шагов) и `memory_open(refs)`.
5. **Чат-игры и «Башня» (`chat_game`, `games.py`, `clocktower/*`, `skills/clocktower_snv.md`):** в рамках инварианта `52 тула / 30 832 симв.` инструмент `chat_game` расширен до 6 режимов (`clocktower`, `spy`, `danetki`, `quiz`, `crop_guess`, `custom_show`) с поддержкой ЛС-моста и судейского `scope="grimoire"` (см. [Чат-игры, ведущий и движок «Башня»](./chat-games-and-clocktower.md)). В `delete_my_message` (`tools.py#L974-L999`) перенос в другой топик (`move_to_topic > 0`) и орг-чистки логируются как `neutral`, не искажая негативный фидбек.
5. **Чат-скоуп `toster_archive` (`tool_domains/toster_archive.py#L136-L570`):** подключается к списку инструментов хода только для разрешённых чатов (`TOSTER_ARCHIVE_CHATS` + ЛС с Owner) при наличии файла `TOSTER_ARCHIVE_DB`, не увеличивая глобальный бюджет `TOOL_SCHEMAS`. Открывает БД в `mode=ro` (`timeout=15.0`) с единым снимком `BEGIN DEFERRED` (без TOCTOU `KeyError`), фильтрует строго `stage='done'`, ищет по SQL-ограниченному FTS5 (`ё → е`) + L2-нормализованным векторным пассажам (RRF), поддерживает точный `order="oldest"|"newest"`, дробные таймкоды (`_parse_t`), алиасы спикеров (`Клод ↔ Claude`, `Зая ↔ Зэя`, без ложных склеек `Гемма == Гемини` / `Тостер == ТостерГПТ`) и отдаёт `ok: False` при ошибках `read`.
6. **Агентная правка `self_note_*` (`tool_domains/memory_agency.py#L244-L285`):** `memory_change` принимает `ref="self_note_..."` (а для Owner и базовый канон `self_*`) и позволяет Славику редактировать (сохраняя «Раньше думал: ...») или удалять собственные личные заметки в соответствии со Ст. 9 Конституции, с проверкой скоупа чата; `recall(lane="lore")` возвращает community-лор и `self_lore` раздельно.

---

## 3. Хостовый нарезатор стримов `StreamMoments` (`slavik_bot/stream_moments.py`)

Тяжёлая индексация и нарезка длинных видео/стримов вынесены в хостовый сервис `StreamMoments`, доступный из `python_repl` через компактные RPC (`media_index`, `media_status`, `media_find`, `media_clip`, см. `sandbox_bridge.py#L1035-L1085` и `skills/stream_moments.md`):
- **Безопасность и SSRF (`stream_moments.py#L49-L115`, `#L208`):** обязательная проверка `assert_public_url` и `check_url_static` (включая разрешённый media URL), белый список экстракторов `ALLOWED_YTDLP_EXTRACTORS` (без `generic` и `file:`), запрет плейлистов/каналов и live-стримов, `socket_timeout=20`, `max_downloads=1` и лимиты `max_filesize`.
- **Изоляция и защита ФС:** `source_key` жёстко привязан к `chat_id` (проверяется в `status`, `find` и `clip`), запись клипа в `/workspace` идёт через хостовый временный файл и `safe_write_workspace` (`write_fn`, исключает symlink TOCTOU).
- **Ресурсы и блокировки:** все записи в SQLite (`media_sources`, `media_transcripts`) сериализованы под `db._write_lock`, действует LRU-кэш диска `MAX_CACHE_BYTES = 1.5 ГБ`, таймауты `asyncio.wait_for` с `kill()+wait()` подпроцессов, per-turn RPC-лимиты, ограничение длительности `NON_OWNER_MAX_DURATION_SEC = 30 мин` (vs `8 ч` для Owner) и отмена фоновых задач в `StreamMoments.stop()`.

---

## 4. `SandboxWarmPool` и безопасный Docker REPL (`sandbox_repl.py`, `sandbox_bridge.py`, `sandbox_worker.py`)

```mermaid
flowchart LR
    BOOT["Старт бота (_on_authorized)"] --> WARM["SandboxManager.start_warm_pool(1)"]
    WARM --> C1["Standby-контейнер slavik-repl-warm-* (--network=none, --read-only, 1024MB, 2 CPU)"]
    C1 --> PRE["Фоновый пре-импорт numpy / pandas / matplotlib Agg / PIL / DejaVuSans"]
    CALL["Первый python_repl чата"] --> SWAP["O(1) rename swap /workspace (_swap_workspace_into_warm)"]
    SWAP --> EXEC["Мгновенное исполнение (boot_ms ≈ 0) + пополнение пула в фоне"]
    EXEC --> GATE["send_photo / send_album: preflight ≤15ms + sniff_media_kind + MediaEgressGate"]
```

- **Изоляция и лимиты (`sandbox_repl.py`):** контейнеры `slavik-sandbox:v5` с `--network=none`, `--read-only`, `--cap-drop=ALL`, `1024MB RAM`, `2.0 CPU`, `96 PIDs`, `250MB /workspace`, таймауты `150s exec / 360s RPC` (макс. `80 RPC`), `IDLE_TTL_SEC = 7200.0`.
- **Безопасность исходящего `send_album` (`sandbox_bridge.py#L745-L785`):** в `v10.3` каждый элемент альбома проходит `sniff_media_kind` + `MediaEgressGate` (`_assert_media_safe(data, mime=m_mime)`), действует суммарный лимит `100 МБ` на альбом, файлы неподходящих форматов (не фото/видео/GIF) отклоняются, а тип записи (`"video"` vs `"photo"`) и расход медиа-бюджета фиксируются точно после отправки.

---

## Связанные страницы
- [Чат-игры, ведущий и движок «Башня» (Секты и Фиалки)](./chat-games-and-clocktower.md)
- [Жизненный цикл хода в Telegram, контекст и антибан-доставка](./telegram-turn-lifecycle.md)
- [Визуальный контур: RefEngine, арты, TurnAlbum, Visual QA и безопасность медиа](./visual-refs-art-and-safety.md)
- [Наблюдаемость, 6-фазный Waterfall, Экзамен 20/20, Shadow Bench (229) и ИИ-Оценщик](./observability-exams-and-ai-reviewer.md)
- [Технический долг, архитектурные риски и дорожная карта](../governance/tech-debt-risks-and-roadmap.md)
