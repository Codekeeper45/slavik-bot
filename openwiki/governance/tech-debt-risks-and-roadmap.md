---
type: "Справочник"
title: "Технический долг, архитектурные риски и дорожная карта"
description: "Уровень 5: актуальный аудит монолитов Slavik Bot v12.0 (arch score 11.6/15, 71 тестовый файл, 45 модульных файлов), закрытые риски v10.3–v12.0, матрица blast radius, Конституция 10 статей и 6 правил регламента (вкл. restart_guard.py) и приоритеты развития."
tags:
  - governance
  - tech-debt
  - monoliths
  - blast-radius
  - architecture-audit
verified:
  - by: openwiki/0.9.0
    at: 2026-12-08T09:51:05.742Z
sources:
  - id: openwiki-source-8037e2358a2c4f9b2c722a11
    resource: repo://AGENTS.md
  - id: openwiki-source-0612ff143250c43ebbfbb3ba
    resource: repo://PRODUCT.md
  - id: openwiki-source-2eb541d46bb544ba6f513638
    resource: repo://slavik_bot/evolution_scoring.py
  - id: openwiki-source-3c63c6b5722604aabe07fb0d
    resource: repo://slavik_bot/memory.py
  - id: openwiki-source-b68b760abb2f61ae01f3e8ae
    resource: repo://slavik_bot/tool_domains/_shared.py
  - id: openwiki-source-62640df9a45a30d950616eae
    resource: repo://slavik_bot/tool_domains/chat_history.py
  - id: openwiki-source-d2fee580b7705edc07a28094
    resource: repo://slavik_bot/tools.py
  - id: openwiki-source-df076c588ed1528ddb543772
    resource: repo://tests/test_audit_fixes.py
  - id: openwiki-source-ae35fbdae414f2af7a5fbb0b
    resource: repo://tests/test_v103_review_hardening.py
  - id: openwiki-source-3e993daaf7d98d86822a2391
    resource: repo://tests/test_v78_perf_and_timeouts.py
  - id: openwiki-source-54dfed9a2a1a6265c6d787b2
    resource: repo://tests/test_v89_openwiki_p1_fixes.py
  - id: openwiki-source-498f2316aad080cb291fdedd
    resource: repo://tests/test_v90_root_cause_upgrades.py
generated: { by: "antigravity", at: "2026-12-08T09:51:05.742Z" }
---

# Технический долг, архитектурные риски и дорожная карта

> **Зачем нужна эта страница:** когда проект быстро растёт руками ИИ-агентов, главный риск — «тихое усложнение»: файлы превращаются в монолиты, а неосторожная правка открывает уязвимости или ломает скрытые контракты. Эта страница даёт **Owner** актуальную карту технического долга, закрытых рисков и приоритетов на версии **v12.0**.

---

## 1. Подтверждённые факты: аудит монолитов (`v12.0`, балл архитектуры `11.6 / 15`)

`slavik_bot/tools.py` (**`1 752` строк**), `slavik_bot/tool_domains/sandbox_bridge.py` (**`1 973` строк**) и `slavik_bot/sandbox_worker.py` (**`1 947` строк**) удерживаются ниже порога монолита `2 000` строк (`inspect_codebase_architecture()` в `slavik_bot/evolution_scoring.py`: `45` модульных файлов и `71` тестовый файл). Доменная логика инструментов разнесена по модулям в `slavik_bot/tool_domains/` (`archive_find.py`, `archive_mashup.py`, `toster_archive.py`, `chat_info.py`, `chat_history_digest.py`, `dispatch.py`, `sandbox_bridge.py`, `schemas.py`, `primitives.py`, `web_dispatch.py`, `web_suite.py`, `media_social.py`, `memory_agency.py`, `video_inspect.py`, `batch_helpers.py`, `_shared.py`).

Оставшиеся **7 монолитов >2 000 строк** (фактический замер `v12.0`):

| Файл | Строк | Что смешано внутри | Риск изменений |
|---|---:|---|---|
| `slavik_bot/tg_client.py` | 5 734 | Приём событий Telethon, игнор-лист, альбомы, Decision-1, `StyleCoach`, `_generate_and_send_reply`, on-demand STT, 6-фазная телеметрия, тикер `media_outbox`, Sleep Cycle. | **Критический** — главный оркестратор системы. |
| `slavik_bot/db.py` | 5 576 | Схема `SCHEMA_SQL`, `MIGRATIONS`, `_write_lock`, RO WAL-пул, CRUD чатов/сообщений/квот/медиа/игр/телеметрии, атомарный бэкап `export_chat_context`. | **Критический** — единая точка хранения состояния. |
| `slavik_bot/memory_engine/engine.py` | 3 705 | Запись фактов/портретов, lock-free RO System 1 recall с RAM-кэшем ≤50ms, Eq.1/Eq.2 граф и локальная семантика, федерация, System 2 и GDPR `forget_user` (ниже 4 000 строк после выноса `relationships.py`, `dream.py`, `associations.py`, `maintenance.py`). | **Высокий** — влияет на точность контекста и latency каждого хода. |
| `slavik_bot/web_ui.html` | 3 284 | Разметка админки (вкл. виджет «Здоровье провайдеров и лимиты CliProxy» v12.0) и inline-JS классических вкладок рядом с вынесенным `base.css` и ES-модулями `static/panel/`. | **Высокий** — сократился более чем на 1 000 строк после выноса `base.css`, но остаётся монолитом. |
| `slavik_bot/art_pipeline.py` | 2 986 | Подготовка промптов (Prompt Master + Vision), референсы, мульти-арт батчинг с `TurnAlbum`, Visual QA без локальной NSFW-цензуры и доставка. | **Средний/Высокий** — чувствителен к контрактам референсов и Ст. 6 Конституции. |
| `slavik_bot/llm.py` | 2 931 | Роутинг OpenCode Go / CliProxy / OpenRouter / Google GenAI / Fish Audio, адаптивный `reasoning_effort`, KV-cache affinity, Decision-1, Vision, видео-зрение и STT с эскалируемым 429-кулдауном. | **Критический** — общая шина всех ИИ-вызовов. |
| `slavik_bot/commands.py` | 2 582 | Все текстовые команды владельца и участников в Telegram (вкл. `/славик сброс` с двухшаговым кодом и бэкапом). | **Средний** — пересекается с частью операций веб-панели. |

### Закрытые пакеты рисков (`v10.3` → `v12.0`)

В серии релизов `v10.3–v12.0` закрыты и закреплены реальными контрактными тестами (`test_v103_review_hardening.py` … `test_v120_upgrades.py`):
1. **Безопасность `StreamMoments`, `sandbox_bridge` и админки:** закрыты SSRF (`assert_public_url`, запрет `generic`/`file:` в `yt-dlp`), утечка кросс-чатовых `source_key`, symlink TOCTOU, обход `MediaEgressGate` в `send_album`, fail-closed CSRF (`Origin`/`Referer`) и маскировка секрета `cliproxy_management_password` из `/api/status` и `/api/settings` (v12.0).
2. **Надёжность релизов, доставки и длинных задач (`v11.9–v12.0`):** добавлен `media_outbox.py` для отложенных рендеров, перехват `SIGTERM` в `_Server` (`main.py`), и исправлены ложные `ЗАНЯТО` после рестарта в `scripts/restart_guard.py` (сброс старых незакрытых записей на событии `lifecycle` `starting`/`ready`).
3. **Качество видеомонтажа и архивных мешапов (`v11.8–v12.0`):** закрыты STT 429-штормы (`Semaphore(2)` + эскалируемый кулдаун + OpenRouter fallback), троттлинг `yt-dlp`/`deno` (`Semaphore(2)` + отказ от сломанного `["web"]`), перепутанные спикеры в `toster.db` (персистентный кэш `bad_speakers.json` + авто-QA `verify_mashup_speakers`), статичные кадры на TTS (`live_video_clip`) и скачки громкости/тона при склейке слов (`word_splice`).
4. **Сохранность истории, ЧС, Visual QA и Zero-Docker интроспекция:** безопасная дозагрузка `history_sync`, закрытые 4 обхода игнор-листа, честный `TurnAlbum` и `chat_info` + `tg://user?id=`.

---

## 2. Матрица последствий изменений (Blast Radius) и жёсткие контракты тестов

```mermaid
flowchart LR
    subgraph HighRisk["Зона максимального blast radius"]
        DB["db.py (схема + WAL/RO + бэкапы)"]
        TG["tg_client.py (_generate_and_send_reply)"]
        LLM["llm.py (роутинг + effort + кэш)"]
        TOOLS["tools.py + tool_domains/* (52 тула)"]
        SM["stream_moments.py (yt-dlp + ffmpeg + STT)"]
    end

    subgraph Guardrails["Жёсткие автоматические стражи в tests/"]
        AST["test_audit_fixes.py::test_h1_static_ast_signatures"]
        SRC["test_v78_perf_and_timeouts.py (inspect.getsource)"]
        EXM["benchmark_suite.py (20 инвариантов)"]
        V103["test_v103_review_hardening.py (реальная DB)"]
    end

    DB --> TG
    DB --> TOOLS
    LLM --> TG
    LLM --> TOOLS
    SM --> TOOLS
    AST -.->|"Проверяет self.* (MRO миксинов) и 20 кросс-атрибутов"| HighRisk
    SRC -.->|"Проверяет таймауты, ro_sem и запрет _match_skill_hint"| TG
    EXM -.->|"Проверяет 52 тула, RO WAL, chat_sql, #msg_id, биллинг"| HighRisk
    V103 -.->|"Проверяет SSRF, history_sync, ЧС, TurnAlbum, QA, chat_info"| HighRisk
```

### Жёсткие контракты, о которых обязан знать каждый агент

1. **Конституция разработки (`AGENTS.md#L18-L41`):** 10 статей свободного обучаемого агента (Преамбула, ст. 1–10: прямой запрет хардкода сценариев и самовольных ограничений, 4 рычага улучшений — поведение/среда/инструменты/память, речевая ДНК `persona.py`, провайдерная фильтрация артов в ст. 6, фактчекинг и приёмка по наблюдаемому результату) + 6 правил операционного регламента (включая обязательный `python scripts/restart_guard.py` перед рестартом на Kubik в п. 4).
2. **Статический AST-анализ сигнатур (`tests/test_audit_fixes.py#L69-L145`):** парсит AST всех `slavik_bot/*.py` и через `inspect.signature` проверяет каждый вызов `self.<method>()` (с учётом MRO миксинов `ToolExecutor`) и кросс-модульные вызовы по **20 ключевым атрибутам** (`db`, `llm`, `sender`, `art`, `quotas`, `memory`, `sandbox`, `living`, `commands`, `fish`, `settings`, `bot`, `media_gate`, `vec_mem`, `games`, `skills_forge`, `sticker_pack`, `diag`, `enrichment`, `stream_moments`).
3. **Инспекция исходного кода (`tests/test_v78_perf_and_timeouts.py#L33-L51`):** фиксирует сохранение бюджетов (`DEFAULT_EXEC_TIMEOUT_SEC == 150.0`, `RPC_EXTRA_BUDGET_SEC == 540.0`, `MAX_RPC_PER_EXEC == 80`, `MAX_TURN_WALL_SEC == 900.0`), таймаутов в `_generate_and_send_reply` (`600.0` для `video_director`, `420.0` для `python_repl`, `150.0` для прочих), `ro_sem = asyncio.Semaphore(6)` и отсутствие удалённого regex-роутера `_match_skill_hint`.
4. **Контракты бюджетов и каталога (`test_v80`, `test_v93_shadow_bench`, `test_v96`, `test_v120_upgrades`):** `build_static_system_prompt(...)` `≤ 18 500` символов, все **54** глобальные схемы в `TOOL_SCHEMAS` начинаются с `КОГДА:` и суммарно `< 31 100` символов (`31 088`), `sandbox_bridge.py` `< 2 000` строк (`1 973`), а `memory_engine/engine.py` `< 4 000` строк (`3 705`).

---

## 3. Гипотезы и наблюдения

- **Рост `tg_client.py` (5 734 строк), `db.py` (5 576 строк) и приближение `sandbox_bridge.py` (1 973) / `sandbox_worker.py` (1 947) к 2 000:** при следующем расширении RPC-песочницы стоит вынести медиа- и архивные RPC из `sandbox_bridge.py` в отдельный доменный модуль, чтобы не пробить порог 2 000 строк.
- **Узкое место `db._write_lock`:** при активном бэкфилле `history_sync` и параллельном `StreamMoments` все записи корректно сериализуются через `_write_lock` (батчами `save_messages_batch`), но при дальнейшем росте числа чатов выделение репозиториев и профилирование длительности транзакций станет следующим логичным шагом.

---

## 4. Рекомендации по безопасному развитию (приоритеты)

| Приоритет | Направление | Конкретное действие | Ожидаемый эффект |
|---|---|---|---|
| **P1** | Декомпозиция `tg_client.py` и `db.py` | Вынести из `tg_client.py` модули обработки реакций/игнор-листа/STT и разбить `db.py` на репозитории (`chats`, `messages`, `telemetry`, `evals`), сохраняя инварианты `test_v78` и `test_h1`. | Поднятие архитектурного балла с `11.6` к `13.5+ / 15`. |
| **P2** | Миграция `web_ui.html` и классического `/api/*` | Постепенно перенести оставшиеся вкладки `web_ui.html` (`3 284` строк) в ES-модули `static/panel/views/*.js` и `panel/routers/`. | Устранение фронтенд-монолита и дублирования слоёв API. |
| **P3** | Декомпозиция `llm.py` (`2 931` строк) и удержание `sandbox_bridge.py` `< 2 000` | Вынести адаптеры TTS/STT из `llm.py` и архивные/видео RPC из `sandbox_bridge.py` (`1 973` строк). | Вывод `llm.py` ниже порога 2 000 строк и запас роста для студии. |
| **P3** | Регулярный прогон Shadow Bench и Экзамена | Запускать детерминированный `benchmark_suite` (20/20), полный `pytest` и выборочные live-прогоны `run_shadow_bench.py` перед крупными сменами моделей или промпта. | Непрерывный контроль качества и отсутствие скрытых регрессий. |

---

## Связанные страницы
- [Быстрый старт и карта документации Slavik Bot](../quickstart.md)
- [Глобальная архитектура и карта подсистем Slavik Bot](../architecture/system-map.md)
- [Конфигурация, деплой, CLI-утилиты и тестовая база](../reference/config-deployment-and-tests.md)
- [Агентные инструменты (52), батчинг, StreamMoments и песочница](../mechanisms/tools-sandbox-and-skills.md)
- [Наблюдаемость, 6-фазный Waterfall, Экзамен 20/20, Shadow Bench (229) и ИИ-Оценщик](../mechanisms/observability-exams-and-ai-reviewer.md)
