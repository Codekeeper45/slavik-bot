---
type: "Справочник"
title: "Технический долг, архитектурные риски и дорожная карта"
description: "Уровень 5: актуальный аудит монолитов Slavik Bot v10.7 (arch score 11.3/15), закрытые риски аудитов, матрица blast radius, расширенная Конституция 10 статей (свободный обучаемый агент, 4 рычага, анти-хардкод) и приоритеты развития."
tags:
  - governance
  - tech-debt
  - monoliths
  - blast-radius
  - architecture-audit
verified:
  - by: openwiki/0.9.0
    at: 2026-12-06T17:51:59.289Z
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
generated: { by: "antigravity", at: "2026-12-06T17:51:59.289Z" }
---

# Технический долг, архитектурные риски и дорожная карта

> **Зачем нужна эта страница:** когда проект быстро растёт руками ИИ-агентов, главный риск — «тихое усложнение»: файлы превращаются в монолиты, а неосторожная правка открывает уязвимости или ломает скрытые контракты. Эта страница даёт **Owner** актуальную карту технического долга, закрытых рисков и приоритетов на версии **v10.3**.

---

## 1. Подтверждённые факты: аудит монолитов (`v10.3`, балл архитектуры `11.3 / 15`)

`slavik_bot/tools.py` (**`1 741` строк**) остаётся компактным фасадом вне списка монолитов `>2 000` строк (`inspect_codebase_architecture()` в `slavik_bot/evolution_scoring.py`): его доменная логика разнесена по 14 модулям в `slavik_bot/tool_domains/` (включая `chat_info.py`, `chat_history_digest.py`, `dispatch.py`, `sandbox_bridge.py`, `schemas.py`, `primitives.py`, `web_dispatch.py`, `web_suite.py`, `media_social.py`, `memory_agency.py`, `analytics.py`, `batch_helpers.py`, `_shared.py`).

Оставшиеся **7 монолитов >2 000 строк** (актуальный замер `v10.3`):

| Файл | Строк | Что смешано внутри | Риск изменений |
|---|---:|---|---|
| `slavik_bot/tg_client.py` | 5 443 | Приём событий Telethon, игнор-лист, альбомы, Decision-1, `StyleCoach`, `_generate_and_send_reply`, on-demand STT, 6-фазная телеметрия, Sleep Cycle. | **Критический** — главный оркестратор системы. |
| `slavik_bot/db.py` | 5 310 | Схема `SCHEMA_SQL`, `MIGRATIONS`, `_write_lock`, RO WAL-пул, CRUD чатов/сообщений/квот/медиа/телеметрии, атомарный бэкап `export_chat_context`. | **Критический** — единая точка хранения состояния. |
| `slavik_bot/web_ui.html` | 4 314 | Разметка админки, встроенные стили и inline-JS классических вкладок рядом с ES-модулями `static/panel/`. | **Высокий** — трудно ревьюить без дальнейшего выноса в `static/panel/views/`. |
| `slavik_bot/memory_engine/engine.py` | 3 997 | Запись фактов/портретов, lock-free RO System 1 recall с RAM-кэшем ≤50ms (stale-while-revalidate для плотной матрицы), Eq.1/Eq.2 граф и локальная семантика по умолчанию, федерация, System 2 и GDPR `forget_user`. Вынос таймлайна отношений в `relationships.py`, ночного сна в `dream.py` и ассоциаций в `associations.py` удерживает файл ниже порога 4 000 строк. | **Высокий** — влияет на точность контекста и latency каждого хода. |
| `slavik_bot/art_pipeline.py` | 2 662 | Подготовка промптов (Prompt Master + Vision), референсы, мульти-арт батчинг с `TurnAlbum`, Visual QA без локальной NSFW-цензуры и доставка. | **Средний/Высокий** — чувствителен к контрактам референсов и Ст. 6 Конституции. |
| `slavik_bot/commands.py` | 2 434 | Все текстовые команды владельца и участников в Telegram (вкл. `/славик сброс` с двухшаговым кодом и бэкапом). | **Средний** — пересекается с частью операций веб-панели. |
| `slavik_bot/llm.py` | 2 242 | Роутинг OpenCode Go / CliProxy / Google GenAI / Fish Audio, адаптивный `reasoning_effort`, KV-cache affinity, Decision-1, Vision и STT. | **Критический** — общая шина всех ИИ-вызовов. |

### Закрытый пакет критических и архитектурных рисков (`v10.3`, аудит 06.12.2026)

По результатам полного ревью 15 коммитов (`56b4662..019c76c`) и инцидента `sharysteam18/1/26955` в **v10.3** устранены и покрыты реальными контрактными тестами (`tests/test_v103_review_hardening.py`):
1. **Безопасность `StreamMoments` и `sandbox_bridge`:** закрыты SSRF (проверка `assert_public_url` / `check_url_static`, запрет `generic`/`file:` в `yt-dlp`), утечка кросс-чатовых `source_key`, symlink TOCTOU при нарезке (`write_fn`), отсутствие таймаутов/LRU-лимита диска (`1.5 ГБ`), незащищённые записи в SQLite без `db._write_lock`, а также дыра в `send_album` песочницы (удалён сломанный `_video_frame_png`, весь альбом идёт через `sniff_media_kind` + `MediaEgressGate`).
2. **Сохранность истории и бэкапов (`history_sync.py`, `db.py`, `commands.py`, `web_panel.py`):** историческая дозагрузка больше не обрезает старые строки (`save_messages_batch` / `prune=False`), учитывает `end_ts`, закрывает хвостовые провалы при простое бота (`tail_until=None`), кэширует пустые «дыры» удалённых сообщений (6 ч TTL) и ставит circuit-breaker на `FloodWaitError`. `export_chat_context()` вынесен в `asyncio.to_thread()` с правами `0600` и вызывается также перед сбросом из веб-панели (`POST /api/chats/{id}/reset`).
3. **Игнор-лист и личность владельца:** закрыты все 4 обхода ЧС (включая ЛС, команды, корреляцию follow-up и некэшированный `reply_to_message`); метка `Owner (с аккаунта Славика)` сохраняется во всех форматтерах (`prompt_assembler`, `memory`, `style_coach`).
4. **Честность `TurnAlbum`, квот, Visual QA и реакций:** устранена гонка double-send в `TurnAlbum`, добавлен `skip_cooldown` для мульти-арт батча в одном ходе при строгом соблюдении дневных лимитов, убран локальный визуальный NSFW-пункт в Visual QA по Ст. 6 Конституции, `qa_skipped` честно маркируется ошибкой, а `_do_react` проверяет реальный ответ Telegram перед записью в БД.
5. **Нулевой Docker-доступ к участникам и группам (`chat_info` + `tg://user?id=`):** добавлен 52-й инструмент `chat_info` (`slavik_bot/tool_domains/chat_info.py`) с приватным барьером по ЛС для не-владельцев и нативный рендер `[Имя](tg://user?id=ID)` в `burst_sender.py` даже при `allow_tg_links=False`.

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

1. **Конституция разработки (`AGENTS.md#L18-L41`):** 10 статей, дополненных принципами свободного обучаемого агента (Преамбула, ст. 1–3, ст. 5): прямой запрет хардкода сценариев, `if`-подпорок и самовольных искусственных ограничений; единственные 4 законных рычага улучшений — поведение/обучение, среда, инструменты и контекст/память; закрепление речевой ДНК (`slavik_bot/persona.py`), 6 человеческих регистров, анти-морализаторства и защиты канона/аватарки/памяти; уважение настроек Owner и отказ от локальной цензуры артов (ст. 6); фактчекинг, происхождение медиа, субъектная память и приёмка по наблюдаемому результату + 6 правил операционного регламента.
2. **Статический AST-анализ сигнатур (`tests/test_audit_fixes.py#L69-L145`):** парсит AST всех `slavik_bot/*.py` и через `inspect.signature` проверяет каждый вызов `self.<method>()` (с учётом MRO миксинов `ToolExecutor`) и кросс-модульные вызовы по **20 ключевым атрибутам** (`db`, `llm`, `sender`, `art`, `quotas`, `memory`, `sandbox`, `living`, `commands`, `fish`, `settings`, `bot`, `media_gate`, `vec_mem`, `games`, `skills_forge`, `sticker_pack`, `diag`, `enrichment`, `stream_moments`).
3. **Инспекция исходного кода (`tests/test_v78_perf_and_timeouts.py`):** фиксирует сохранение бюджетов (`DEFAULT_EXEC_TIMEOUT_SEC == 150.0`, `RPC_EXTRA_BUDGET_SEC == 360.0`, `MAX_RPC_PER_EXEC == 80`, `MAX_TURN_WALL_SEC == 600.0`) и наличие `ro_sem = asyncio.Semaphore(6)` в `_generate_and_send_reply`.
4. **Контракты бюджетов и каталога (`test_v80`, `test_v93_shadow_bench`, `test_v96`, `test_v106`, `test_v107`):** `build_static_system_prompt(...)` с 12 стикерами `≤ 18 500` символов (факт v10.7: SFW `17 923`, NSFW `18 259`), все **52** схемы в `TOOL_SCHEMAS` начинаются с `КОГДА:` и суммарно `< 31 100` символов, каталог Shadow Bench содержит **233 кейса**, а `memory_engine/engine.py` удерживается `< 4 000` строк (`3 997`).

---

## 3. Гипотезы и наблюдения

- **Рост `tg_client.py` (5 443 строк) и `db.py` (5 310 строк):** после успешного разбиения `tools.py` именно эти два файла накопили наибольшую связность (за счёт новых фич `StyleCoach`, `TurnAlbum`, `context_enrichment`, `history_sync` и телеметрии).
- **Узкое место `db._write_lock`:** при активном бэкфилле `history_sync` и параллельном `StreamMoments` все записи корректно сериализуются через `_write_lock` (батчами `save_messages_batch`), но при дальнейшем росте числа чатов выделение репозиториев и профилирование длительности транзакций станет следующим логичным шагом.

---

## 4. Рекомендации по безопасному развитию (приоритеты)

| Приоритет | Направление | Конкретное действие | Ожидаемый эффект |
|---|---|---|---|
| **P1** | Декомпозиция `tg_client.py` и `db.py` | Вынести из `tg_client.py` модули обработки реакций/игнор-листа/STT и разбить `db.py` на репозитории (`chats`, `messages`, `telemetry`, `evals`), сохраняя инварианты `test_v78` и `test_h1`. | Поднятие архитектурного балла с `11.3` к `13.5+ / 15`. |
| **P2** | Миграция `web_ui.html` и классического `/api/*` | Постепенно перенести оставшиеся вкладки `web_ui.html` (`4 314` строк) в ES-модули `static/panel/views/*.js` и `panel/routers/`. | Устранение фронтенд-монолита и дублирования слоёв API. |
| **P3** | Декомпозиция `llm.py` (`2 242` строк) | Вынести адаптеры TTS/STT и отдельные провайдеры из `llm.py`, оставив чистый роутинг и fallback-цепочку. | Вывод `llm.py` ниже порога 2 000 строк. |
| **P3** | Регулярный прогон Shadow Bench и Экзамена | Запускать детерминированный `benchmark_suite` (20/20), полный `pytest` и выборочные live-прогоны `run_shadow_bench.py` перед крупными сменами моделей или промпта. | Непрерывный контроль качества и отсутствие скрытых регрессий. |

---

## Связанные страницы
- [Быстрый старт и карта документации Slavik Bot](../quickstart.md)
- [Глобальная архитектура и карта подсистем Slavik Bot](../architecture/system-map.md)
- [Конфигурация, деплой, CLI-утилиты и тестовая база](../reference/config-deployment-and-tests.md)
- [Агентные инструменты (52), батчинг, StreamMoments и песочница](../mechanisms/tools-sandbox-and-skills.md)
- [Наблюдаемость, 6-фазный Waterfall, Экзамен 20/20, Shadow Bench (229) и ИИ-Оценщик](../mechanisms/observability-exams-and-ai-reviewer.md)
