---
type: "Механизм"
title: "Визуальный контур: RefEngine, арты, стикеры и безопасность медиа"
description: "Как RefEngine 2.0 ищет и пиксельно проверяет референсы без ловушек подписей, как ArtPipeline и StickerPackManager генерируют арты и стикерпаки с Visual QA, и как MediaEgressGate обеспечивает fail-closed фильтрацию медиа."
tags:
  - art-pipeline
  - ref-engine
  - stickers
  - media-safety
  - vision
  - ocr
verified:
  - by: openwiki/0.9.0
    at: 2026-12-03T11:11:35.314Z
sources:
  - id: openwiki-source-63c4977fd540243b21a63b19
    resource: repo://slavik_bot/art_pipeline.py
  - id: openwiki-source-483f588e5f424fc9865733e2
    resource: repo://slavik_bot/benchmark_suite.py
  - id: openwiki-source-0b68bf9afe47fbec950a92df
    resource: repo://slavik_bot/llm.py
  - id: openwiki-source-7a259b04520569651b2b2817
    resource: repo://slavik_bot/media_gate.py
  - id: openwiki-source-c03cb24f0b2abc71c7fdd229
    resource: repo://slavik_bot/media_utils.py
  - id: openwiki-source-fa414a7570aa2169b5f8beba
    resource: repo://slavik_bot/ref_engine.py
  - id: openwiki-source-b9ae03d0840402737f21af94
    resource: repo://slavik_bot/sticker_pack.py
  - id: openwiki-source-d2fee580b7705edc07a28094
    resource: repo://slavik_bot/tools.py
generated: { by: "antigravity", at: "2026-12-03T11:11:35.314Z" }
---

# Визуальный контур: RefEngine, арты, стикеры и безопасность медиа

> **Аналогия:** представь художественную студию с тремя строгими сотрудниками. **Реквизитор (`RefEngine`)** не верит подписям на коробках — он раскладывает до 20 кандидатов на одном контактном листе, смотрит на реальные пиксели и отбрасывает «ловушки подписей», когда текст есть только в комментарии, а не на самой картинке. **Художник и редактор (`ArtPipeline`)** собирает аватарки, референсы и режиссёрский промпт (Prompt Master), рисует в фоне, прогоняет работу через художественный контроль (Visual QA + 1 авторемонт), вырезает стикеры 512×512 с белой обводкой и заливает их в официальный пак через `@Stickers`. А на выходе стоит **неподкупный вахтёр (`MediaEgressGate`)**: если фильтр недоступен или кадр видео не декодировался — дверь остаётся наглухо закрытой (`fail-closed`).

---

## Сквозная последовательность: от запроса арта до доставки в Telegram

```mermaid
sequenceDiagram
    autonumber
    participant USR as Участник чата
    participant TOOL as ToolExecutor (generate_art / refs)
    participant REF as RefEngine 2.0 (ref_engine.py)
    participant Q as QuotaManager
    participant ART as ArtPipeline (art_pipeline.py)
    participant LLM as LLMClient (Prompt Master / Image / Vision)
    participant GATE as MediaEgressGate (media_gate.py)
    participant PACK as SlavikStickerPackManager (@Stickers)
    participant SEND as AntiBanSender → Telegram

    USR->>TOOL: «Нарисуй [персонаж/участник] в сцене X»
    opt Нужны проверенные референсы
        TOOL->>Q: peek_art_remaining() (read-only pre-flight баннер при 0 квоте)
        TOOL->>REF: deep_visual_search(query, on_image_text, precision='strict')
        REF->>REF: Visual Entity Registry + FTS5 (caption/ocr/visual) + Tesseract OCR + стикерпаки
        REF->>LLM: 1-call Contact-Sheet Pixel Judge (тайлы [1..N])
        LLM-->>REF: EXACT_MATCH | CAPTION_ONLY_TRAP | WRONG_CHARACTER | FANART
        REF-->>TOOL: Верифицированные media_id / файлы (+ discovered_vault_ids)
    end
    TOOL->>Q: check_and_consume('art') (кулдаун + суточный лимит)
    Q-->>TOOL: allowed=True
    TOOL->>ART: Постановка фоновой задачи ArtJob (status='queued')
    ART->>LLM: run_prompt_master() + сбор аватарок/рефов (с EXPLICIT REFERENCE USAGE DIRECTIVES)
    ART->>LLM: generate_image(prompt, ref_images, allow_nsfw)
    LLM-->>ART: img_bytes, mime
    opt visual_qa_enabled == '1'
        ART->>LLM: visual_qa_check() → при браке status='qa_repair' + 1 повтор
    end
    ART->>GATE: check_bytes(allow_nsfw=..., SFW или 18+ красные линии + изоляция :nsfw=1)
    GATE-->>ART: safe=True (иначе ValueError → безопасное объяснение)
    opt as_sticker=True
        ART->>ART: convert_image_to_sticker_webp() (512x512 RGBA + die-cut обводка)
        opt allow_nsfw=False
            ART->>PACK: add_sticker() через @Stickers (авто-перекат свыше 118 стикеров)
            PACK-->>ART: InputDocument из официального пака
        end
    end
    ART->>SEND: send_file_safe() + архив в чат-галерею + трейс trigger_kind='art_bg' + bot_version
```

---

## RefEngine 2.0: поиск референсов и защита от «ловушек подписей» (`slavik_bot/ref_engine.py`)

Обычный текстовый поиск по истории чата страдает от 4 слепых зон (например, в подписи к посту написано имя персонажа, а на самой картинке — другой арт или фан-арт). `RefEngine` (`slavik_bot/ref_engine.py:1-1617`) закрывает все четыре:

1. **Строгое разделение полей медиа (`media_ocr_index` + `media_ocr_fts`):** для каждого фото/стикера хранятся три отдельных поля — `caption_text` (подпись в Telegram), `ocr_text` (текст **на самих пикселях**, локальный `tesseract -l rus+eng`, 0 токенов, ~0.15с) и `visual_desc`. Поиск по `field='ocr_text'` физически не может совпасть с текстом в подписи.
2. **Реестр визуальных сущностей (`visual_entities`):** делит персонажей на пространства имён `community_oc` (локальные маскоты чата), `public_canon` (известные персонажи) и `real_person`, хранит `anchor_media_ids`, обязательные признаки `must_have`, анти-путаницу `not_to_confuse_with` и каноническую ссылку `canon_source_url`.
3. **1-вызовный Contact-Sheet Pixel Judge (`build_contact_sheet_bytes` + `judge_candidates_pixels`):** склеивает до `20` (макс. `24`) кандидатов на один контактный лист с жёлтыми бейджами `[1]..[N]` на светло-нейтральном фоне и за **один** вызов Vision получает вердикт по каждому тайлу:
   - `EXACT_MATCH` (может быть сразу у нескольких подходящих тайлов — с `style_note`, описывающим различия);
   - `CAPTION_ONLY_TRAP` (текст был в подписи Telegram, но отсутствует на реальных пикселях — детерминированно допроверяется в `deep_visual_search`, строки `1502-1512`);
   - `WRONG_CHARACTER`, `WRONG_TEXT`, `FANART_OR_GENDERBEND`, `NOT_FOUND`.
4. **Честный контракт `strict` vs `creative` (`verify_and_select_refs`):** в режиме `strict` при отсутствии точного пиксельного совпадения движок **не подменяет** референс случайным «похожим» фото, а честно возвращает отказ и список пойманных ловушек.
5. **Автопоиск и кэш стикерпаков чата (`discover_chat_sticker_packs`, `download_sticker_pack_cached`):** находит стикерпаки из сообщений и ссылок чата, скачивает с атомарной записью `_atomic_write_in_dir` (через `O_NOFOLLOW`) и держит ограниченный LRU-кэш до `40` паков (`_prune_sticker_cache`).
6. **Умная интеграция с `ToolExecutor` в v9.0 (`tools.py:6747-6910`, `2534-2610`):**
   - `find_chat_references` делает read-only pre-flight проверку `peek_art_remaining()` (если арт-квота на нуле — сразу вставляет предупреждение) и регистрирует найденные сейф-ID в `ToolContext.discovered_vault_ids`.
   - `chat_inspect_image` поддерживает явный параметр **`media_id`** (и автоматически распознаёт ID из `media_vault`, если модель по привычке передала его в `message_id`), а инструкцию детального аудита осей/легенд подмешивает **только** для графиков и диаграмм (не загромождая разбор обычных фото и скриншотов).

---

## Загрузка медиа без ловушек и разбор видео/GIF (`slavik_bot/media_utils.py`)

- **Защита от `thumb=-1` (`PhotoStrippedSize`):** Telethon по умолчанию может отдать микро-превью 40×30 пикселей. `download_best_visual()` выбирает максимальное доступное качество фото/стикера.
- **3-кадровый контактный лист для видео и GIF (`extract_video_keyframes_sheet`):** для GIF использует быстрый чистый Pillow (начало / середина / финал), для видео — `ffprobe` + `ffmpeg`, склеивает до 3 подписанных кадров в один JPEG (`_build_keyframes_contact_sheet`) и формирует компактную шапку метаданных (`[Видео/GIF: WxH, длительность, fps, кодек, КБ, звук]`), чтобы Vision-модель видела динамику ролика за 1 вызов.

---

## Генерация артов, стикерсетов и Visual QA (`slavik_bot/art_pipeline.py`)

### Основные этапы `ArtPipeline._run_job()`
1. **Сбор контекста и референсов:** извлекает упомянутых участников чата (`extract_requested_participants`, `resolve_participant_in_chat`), их реальные аватарки (`_fetch_avatar`), локальные рефы (`find_chat_visual_refs`), внешние URL через SSRF-безопасный `_download_safe_ref_url()` и переводит задачу через **`run_prompt_master()`** (формирует чистый промпт с картой прикреплённых референсов).
2. **Генерация и Visual QA + 1 авторемонт:** вызывает `llm.generate_image()`, затем при `visual_qa_enabled == "1"` прогоняет `visual_qa_check()`. При браке (искажения, несоблюдение рефа или SFW-нарушение) переводит `ArtJob.status = "qa_repair"` и делает 1 исправляющую генерацию с подсказкой `hint`.
3. **Обработка стикеров и сетов 2×2 / 3×2:**
   - `convert_image_to_sticker_webp()` анализирует все 4 края периметра на однородность студийного фона (светлый фон `>=82%` / тёмный `>=94%` и `>=90%` на каждой стороне), чтобы аккуратно вырезать фон floodfill-ом с 1px anti-halo choke для иллюстраций, но **не прогрызать дыры** в реальных фото (для фото делается скруглённый прямоугольник); масштабирует и вверх, и вниз на холст `512×512`, добавляет белую die-cut обводку и сжимает в WebP `<= 500 КБ`.
   - `slice_sticker_sheet()` обрезает внешние поля листа 2×2 (4 стикера) или 3×2 (6 стикеров) и ищет центр самого широкого белого «желоба» в полосе `±18%` вокруг каждого шва.
4. **Устойчивость и чистая телеметрия фоновых задач (`art_pipeline.py:1761-1778`, `2324-2342`):** `drain_active_jobs()` корректно завершает активные арты при остановке процесса, `resume_interrupted_jobs()` подхватывает прерванные задачи младше `600с` после рестарта, а финальные трейсы `art_delivered` и `sticker_set_delivered` явно помечаются `trigger_kind="art_bg"` и `bot_version=get_bot_version()`, чтобы фоновая доставка артов не смешивалась с метриками текстового ядра `core_llm`.

### Известная регрессия: Toster `#744472` (`EXPLICIT REFERENCE USAGE DIRECTIVES`)
В `art_pipeline.py:1492, 1615-1617` к промпту генерации добавляется служебный заголовок **`EXPLICIT REFERENCE USAGE DIRECTIVES`**. Ранее слово `explicit` в `NSFW_BLOCKLIST_PATTERNS` ложно срабатывало на этот заголовок и блокировало совершенно безобидные SFW-арты! Проблема устранена уточнением паттерна в `llm.py:43` (`sexually\s+explicit` вместо голого `explicit`), а защита от возврата регрессии закреплена кейсом #8 «Экзамена Славика» (`art_regression_744472` в `benchmark_suite.py:301-316`).

---

## Официальный стикерпак Славика (`slavik_bot/sticker_pack.py`)

`SlavikStickerPackManager` автоматизирует диалог с официальным ботом Telegram `@Stickers` под `asyncio.Lock`:
- **Два пака:** статический (`Стикеры Славика`, перекат в `#2`, `#3` при достижении `MAX_STICKERS_PER_PACK = 118` из лимита 120) и видео-пак (`Видео-стикеры Славика`, перекат при `MAX_VIDEO_STICKERS_PER_PACK = 48` из 50).
- **Подготовка (`prepare_sticker_png_for_bot`):** строго `<=512×512` RGBA (одна сторона ровно `512`) и `<=500 КБ` (PNG или fallback WebP).
- **Строгий diff против `before_ids`:** после загрузки перечитывает `GetStickerSetRequest` и берёт только реально добавленный документ (`added_only[-1]`), сохраняет его `InputDocument` в локальную таблицу стикеров — благодаря этому стикер отправляется в чат как кликабельная часть пака («Добавить стикерпак»).
- **Защита публичного пака от 18+:** при `allow_nsfw=True` сгенерированные стикеры отправляются **отдельным WebP-файлом** и **не добавляются** в публичный стикерпак Славика (`art_pipeline.py:1669, 2202`).

---

## Fail-Closed шлюз безопасности медиа (`slavik_bot/media_gate.py`)

`MediaEgressGate` — единая контрольная точка для всех исходящих и сохраняемых в Медиа-сейф изображений, GIF и видео:

1. **Определение реального типа по magic bytes (`sniff_media_kind`):** не доверяет расширению файла (распознаёт JPEG, PNG, WebP, GIF, BMP, TIFF, MP4/MOV `ftyp`, WebM/MKV `EBML`, AVI, FLV). Невизуальные файлы (`other`) пропускает.
2. **Двухуровневый постоянный кэш в SQLite (`media_safety_cache`) с изоляцией 18+ режима:**
   - в SFW-режиме (`allow_nsfw=False`): точный `SHA-256` байтов + **64-битный перцептивный `dHash`** (`DHASH_MAX_HAMMING = 4`, только для статических однокадровых картинок — никогда не одобряет GIF/видео по первому кадру!);
   - в 18+ режиме (`allow_nsfw=True`): ключ кэша изолируется суффиксом `f"{sha}:nsfw=1"` с пустым `dhash=""` (`media_gate.py:197-205, 267-269`), чтобы взрослые арты, прошедшие проверку красных линий в 18+ чате, никогда не отравляли SFW-кэш и `dHash`-пул.
3. **Многокадровая проверка анимаций и видео:**
   - для GIF/WebP `LLMClient.check_image_safety(..., allow_nsfw=...)` проверяет до 4 кадров;
   - для видео `extract_video_frames()` извлекает через `ffprobe`/`ffmpeg` до 4 равномерных кадров (если на длинном видео удалось достать `< 2` кадров — **жёсткий fail-closed блок** `video_decode_failed`).
4. **Аудит и fail-closed:** `assert_safe(..., allow_nsfw=...)` при `safe=False` поднимает `PermissionError("ОТКАЗ_ФИЛЬТРА: ...")`, все решающие вердикты пишутся в `media_safety_cache` и `audit_log` (`image_safety`, с меткой `[18+]` для 18+ проверок), а временные сбои (`safety_check_unavailable`, `video_decode_failed`) не кэшируются.

---

## Связи с другими подсистемами и последствия изменений

| Связанная страница | Характер связи | Последствия изменений |
| :--- | :--- | :--- |
| [LLM-шлюз, Decision-1, Vision и голосовой контур](./llm-models-and-voice.md) | Обеспечивает `generate_image()`, `vision_describe()`, `check_image_safety()` и текстовые блоклисты. | Любое расширение `NSFW_BLOCKLIST_PATTERNS` нужно проверять на регрессию `#744472` (`EXPLICIT REFERENCE USAGE DIRECTIVES`). |
| [Квоты, тарифные планы и защита от флуда](./quotas-and-antiabuse.md) | Перед постановкой `ArtJob` списывает квоту `kind="art"` и проверяет `art_cooldown_sec`. | Изменение порядка проверки квот откроет обход кулдауна артов. |
| [Инструменты агента, Docker-песочница и навыки](./tools-sandbox-and-skills.md) | Вызывает `ArtPipeline` и `RefEngine` как из `ToolExecutor`, так и по RPC `slavik.generate_image()` из Docker-песочницы. | Синхронный `ArtPipeline.generate_sync()` используется именно песочницей — смена его сигнатуры сломает RPC-мост. |
| [База данных, схемы и состояние](../reference/database-and-state.md) | Таблицы `visual_entities`, `media_ocr_index`, `media_ocr_fts`, `media_safety_cache`, `media_vault`, `stickers`, `art_jobs`. | Каталог `data/media_vault/` и кэш стикерпаков хранят бинарные файлы на диске. |
| [Глобальная архитектура и карта подсистем](../architecture/system-map.md) | Показывает визуальный контур и его связи с хранилищем. | — |

---

## Подтверждённые факты, наблюдения и рекомендации

### Подтверждённые факты
- `RefEngine.judge_candidates_pixels` использует 1-вызовный контактный лист с пронумерованными тайлами `[1..N]` и явно выделяет класс `CAPTION_ONLY_TRAP`.
- `MediaEgressGate` применяет 64-битный `dHash` (Хэмминг `<= 4`) строго к статическим SFW-изображениям, для 18+ режима изолирует кэш ключом `sha256:nsfw=1` (без `dHash`), а для видео требует извлечения `>= 2` кадров (`fail-closed` при ошибке декодирования).
- `ArtPipeline` прогоняет готовые изображения, листы стикеров, `generate_sync` и скачиваемые веб-референсы через `MediaEgressGate.check_bytes(..., allow_nsfw=allow_nsfw)` / `LLMClient.check_image_safety(...)` **в обоих режимах** (в 18+ чатах блокируются пиксельные красные линии CSAM/gore/extremism), при этом в `allow_nsfw=True` чатах стикеры по-прежнему не публикуются в публичный стикерпак Славика (`art_pipeline.py:1675, 2210`).

### Наблюдения и техдолг
- `slavik_bot/art_pipeline.py` (2 433 строки) совмещает Prompt Master, сбор референсов, генерацию, Visual QA, стикерпаки и синхронный мост для песочницы.

### Рекомендации
- Регулярно следить в телеметрии за счётчиком `caption_traps_caught` в `ref_deep_search` и событиями `art_safety_block`: они показывают, сколько ложных референсов отбил RefEngine 2.0 и как отрабатывает пиксельный фильтр в обоих режимах.
