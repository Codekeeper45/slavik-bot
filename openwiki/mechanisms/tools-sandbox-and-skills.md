---
type: "Механизм"
title: "Агентные инструменты (50), батчинг, SandboxWarmPool и навыки"
description: "Арсенал из 50 инструментов Slavik Bot v9.6, модульная архитектура tool_domains/* после декомпозиции tools.py (1 380 строк), 5 новых ортогональных примитивов, 8 батч-инструментов, SandboxWarmPool с фоновым пре-импортом и локальным image preflight."
tags: [tools, tool-domains, primitives, batching, sandbox, warm-pool, skills, v9-6]
verified:
  - by: openwiki/0.9.0
    at: 2026-12-03T18:57:47.960Z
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
  - id: openwiki-source-df37e768100836f89312588f
    resource: repo://slavik_bot/tool_domains/batch_helpers.py
  - id: openwiki-source-62640df9a45a30d950616eae
    resource: repo://slavik_bot/tool_domains/chat_history.py
  - id: openwiki-source-2634c28d2e6587b408b02aaa
    resource: repo://slavik_bot/tool_domains/dispatch.py
  - id: openwiki-source-cc53dd4c12905bfddec161cd
    resource: repo://slavik_bot/tool_domains/memory_agency.py
  - id: openwiki-source-6bbdc3fa820fa766b14341f8
    resource: repo://slavik_bot/tool_domains/primitives.py
  - id: openwiki-source-42cc6cf7bb992f8f790da12a
    resource: repo://slavik_bot/tool_domains/schemas.py
  - id: openwiki-source-c6b16d56f0d0fd0a20840f26
    resource: repo://slavik_bot/video_meme.py
generated: { by: "antigravity", at: "2026-12-03T18:57:47.960Z" }
---

# Агентные инструменты (50), батчинг, SandboxWarmPool и навыки

> **Аналогия:** вместо одного огромного ящика на 8 400 строк инструменты разложены по 11 компактным секциям `slavik_bot/tool_domains/*`. Рядом с Docker-мастерской теперь дежурит заранее прогретый резервный контейнер (`SandboxWarmPool`), а типовые операции (чтение скиллов, парсинг PDF/DOCX/XLSX/CSV/ZIP, SQL-срезы по чату, живые котировки, нативные опросы и батч-осмотр до 6 картинок одним контакт-листом) выполняются напрямую за миллисекунды без лишних шагов и без урезания лимитов ИИ.

---

## 1. Модульная архитектура `ToolExecutor` (`tools.py` + `slavik_bot/tool_domains/*`)

В **v9.6** монолит `slavik_bot/tools.py` сокращён с `8 434` до **`1 380` строк** и стал фасадом `ToolExecutor`, объединяющим 7 доменных миксинов и 4 общих модуля (все файлы `< 2 000` строк):

| Модуль | Строк | Ответственность |
|---|---:|---|
| `slavik_bot/tools.py` | 1 380 | Фасад `ToolExecutor`, совместимые реэкспорты (`TOOL_SCHEMAS`, `safe_get`, `is_read_only_tool_call`), точка входа для AST-стража |
| `tool_domains/schemas.py` | 946 | Байт-стабильные OpenAI-схемы всех **50 инструментов** (`< 33k` байт, единый префикс `КОГДА:`) |
| `tool_domains/dispatch.py` | 1 951 | Диспетчер `execute()`, кэш read-only результатов, блокировка дублей мутаций, `ContextVar` изоляция и anti-loop nudge при `web_searches_in_turn >= 3` |
| `tool_domains/primitives.py` | 917 | **5 новых ортогональных примитивов:** `read_skill`, `inspect_attachment`, `chat_sql`, `live_quote`, `telegram_poll` |
| `tool_domains/batch_helpers.py` | 182 | Сборка пронумерованного контакт-листа до 6 фото (`build_labeled_contact_sheet`) для 1-шагового Vision и серверный резолвер текстов песен (`resolve_lyrics_for_voice`) |
| `tool_domains/chat_history.py` | 1 903 | `_fetch_tg_history` (локальный SQLite fast-path `period="recent"` <20мс + delta backfill), поиск по чату, `_validate_safe_regex`, `chat_read_context(message_ids=[...])` |
| `tool_domains/web_suite.py` | 1 071 | Батч `web_search(queries=[...])`, `web_image_search(queries=[...], prefer_canon=True)`, `web_inspect_image(urls=[...])`, `send_web_image(urls=[...])`, `fetch_url(urls=[...])`, защита от пустых `site:`-запросов |
| `tool_domains/sandbox_bridge.py` | 1 240 | Мост `python_repl` и RPC-хендлеры хоста (включая `chat_sql`, `live_quote`, скачивание медиа, отправку файлов/альбомов) |
| `tool_domains/media_social.py` | 666 | `send_voice` (в т.ч. `lyrics_query` без копирайт-отказа LLM), стикеры, видео-мемы, игры (`custom_show`), реакции и реплаи |
| `tool_domains/analytics.py` | 488 | Zero-RPC SQLite `chat_analytics` (топ, `night_owls_00_05`, `early_birds_06_11`, пары реплаев, ритм, точный подсчёт терминов) |
| `tool_domains/memory_agency.py` | 288 | `recall`, батч `memory_open(refs=[...])`, `remember`, `memory_change`, `forget_me` |
| `tool_domains/_shared.py` | 286 | Общие константы, ReDoS-паттерны (`_REDOS_ADJACENT_WILDCARD_RE`), нормализаторы и `__all__` |

---

## 2. Пять новых фундаментальных примитивов (арсенал `45 → 50`)

Ни один из новых инструментов не дублирует существующие — каждый закрывает отдельный ортогональный класс операций:

1. **`read_skill` (`primitives.py`):** мгновенное хостовое чтение плейбуков `skills/*.md` и справки SDK (`< 1мс`, **без запуска Docker**).
2. **`inspect_attachment` (`primitives.py`):** хостовый экстрактор (`~30мс` без Docker) для PDF (`pypdf`), DOCX, XLSX, CSV/TSV с автодетектом кодировки (`utf-8`/`cp1251`), ZIP/TAR, исходного кода/логов и предупреждения об опасных APK-файлах.
3. **`chat_sql` (`primitives.py`):** изолированный per-chat `:memory:` SQLite-движок только с таблицей `chat_messages` текущего чата, `PRAGMA query_only=ON`, строгим `set_authorizer` (разрешён только `SELECT`, заблокированы `ATTACH`/`PRAGMA`/`WITH RECURSIVE`/все системные таблицы) и `set_progress_handler`-таймаутом. Позволяет считать слова/символы, бакеты по часам и пары реплаев за `~10мс` (доступен и напрямую, и как SDK-хелпер внутри `python_repl`, включая ускорение `skills/chat_leader_race_gif.md`).
4. **`live_quote` (`primitives.py`):** прямой real-time оракул курсов крипты (Binance/CoinGecko), фиата (open.er-api/Frankfurter с поддержкой `history_days`), погоды (Open-Meteo) и точного времени (`ZoneInfo`) с обязательной меткой `as_of_utc` (`~0.2с`, доступен и внутри `python_repl`).
5. **`telegram_poll` (`primitives.py`):** отправка нативных Telegram-опросов и викторин (`InputMediaPoll` + `Poll(..., hash=0)` + адаптивный `correct_answers=[int]` под Telethon ≥1.42).

### Восемь батч-усилений (меньше раундов без урезания лимитов)
- `chat_inspect_image(message_ids=[...], media_ids=[...])` и `web_inspect_image(urls=[...])` — до 6 изображений склеиваются в 1 пронумерованный контакт-лист (`build_labeled_contact_sheet`) для **одного** Vision-вызова.
- `web_search(queries=[...])` (до 4), `web_image_search(queries=[...])` (до 5), `fetch_url(urls=[...])`, `chat_read_context(message_ids=[...])`, `send_web_image(urls=[...])` (нативный альбом), `memory_open(refs=[...])` — параллельное выполнение за один шаг.
- `send_voice(lyrics_query="...")` — серверный подбор точного куплета через `resolve_lyrics_for_voice` прямо в TTS.

---

## 3. `SandboxWarmPool` и безопасный Docker REPL (`sandbox_repl.py`, `sandbox_worker.py`)

```mermaid
flowchart LR
    BOOT["Старт бота (_on_authorized)"] --> WARM["SandboxManager.start_warm_pool(1)"]
    WARM --> C1["Standby-контейнер slavik-repl-warm-* (--network=none, --read-only, 1024MB, 2 CPU)"]
    C1 --> PRE["Фоновый пре-импорт numpy / pandas / matplotlib Agg / PIL / DejaVuSans"]
    CALL["Первый python_repl чата"] --> SWAP["O(1) rename swap /workspace (_swap_workspace_into_warm)"]
    SWAP --> EXEC["Мгновенное исполнение (boot_ms ≈ 0) + пополнение пула в фоне"]
    EXEC --> PREFLIGHT["send_photo(): <15ms _preflight_image_check против пустых/чёрных PNG"]
```

- **Изоляция и лимиты (`sandbox_repl.py:24-39, 185-350`):** постоянные контейнеры `slavik-sandbox:v5` с настраиваемым `container_prefix` (отдельные префиксы в Shadow Bench), `--network=none`, `--read-only`, `--cap-drop=ALL`, `1024MB RAM`, `2.0 CPU`, `96 PIDs`, `250MB /workspace`, таймауты `150s exec / 360s RPC` (макс. `80 RPC`), глобальный `asyncio.Semaphore(2)` на спавн и увеличенный `IDLE_TTL_SEC = 7200.0` (2 часа тёплой жизни). Метод `stats()` отдаёт `warm_ready`, `warm_hits`, `warm_misses`, `avg_boot_ms` в `/api/v2/telemetry/runtime-health`.
- **Чистый протокол воркера (`sandbox_worker.py`):** `_setup_protocol_channel()` вызывается строго внутри `main()` (а не при импорте модуля — исключает перехват `stdout` в хост-процессе и тестах), фоновый демон прогревает тяжёлые библиотеки, добавлены SDK-хелперы `chat_sql()` и `live_quote()`, а `send_photo()` перед отправкой делает `<15мс` локальную проверку `_preflight_image_check()` на пустой/однотонный холст.

---

## Связанные страницы
- [Жизненный цикл хода Telegram и Speed Engine v9.6](./telegram-turn-lifecycle.md)
- [Наблюдаемость, 6-фазный Waterfall, Экзамен 20/20, Shadow Bench (170) и ИИ-Оценщик](./observability-exams-and-ai-reviewer.md)
- [Технический долг, архитектурные риски и дорожная карта](../governance/tech-debt-risks-and-roadmap.md)
