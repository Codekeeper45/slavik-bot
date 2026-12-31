---
type: "Механизм"
title: "Визуальный контур: референсы, арты и безопасность медиа"
description: "Уровень 3: RefEngine 2.0 с пиксельной проверкой, ArtPipeline со style/framing lock и точной геометрией рук в Prompt Master, проверкой хиральности кистей и in-place ремонтом в Visual QA, art_evidence, art_lessons, TurnAlbum и MediaEgressGate."
tags:
  - art-pipeline
  - turn-album
  - visual-qa
  - ref-engine
  - stickers
  - media-safety
  - vision
  - ocr
verified:
  - by: openwiki/0.9.0
    at: 2026-12-31T09:33:03.570Z
sources:
  - id: openwiki-source-fae10794006dd716e2af122e
    resource: repo://slavik_bot/album_batch.py
  - id: openwiki-source-20f98711fe512d90bf7a9bc2
    resource: repo://slavik_bot/art_base.py
  - id: openwiki-source-fd685ed37d15658837fb9ba7
    resource: repo://slavik_bot/art_director.py
  - id: openwiki-source-73ed4738415567742ecde264
    resource: repo://slavik_bot/art_evidence.py
  - id: openwiki-source-63c4977fd540243b21a63b19
    resource: repo://slavik_bot/art_pipeline.py
  - id: openwiki-source-2365acb85802c42426f64ad3
    resource: repo://slavik_bot/art_qa.py
  - id: openwiki-source-3d2ac01b706c47f821ecf350
    resource: repo://slavik_bot/art_references.py
  - id: openwiki-source-32cf1170afa2fb5ffe3038a6
    resource: repo://slavik_bot/art_review.py
  - id: openwiki-source-db64028135e4ca703ddf1bc9
    resource: repo://slavik_bot/art_run_stages.py
  - id: openwiki-source-9b613fc2feaea997c9b64335
    resource: repo://slavik_bot/art_run_state.py
  - id: openwiki-source-3ea3df107e81086c9d17bbd7
    resource: repo://slavik_bot/art_runner.py
  - id: openwiki-source-5c74030922f0e3cb3234ac1f
    resource: repo://slavik_bot/art_stickers.py
  - id: openwiki-source-6eb8a7ac13f25e41428f8ce2
    resource: repo://slavik_bot/art_submit.py
  - id: openwiki-source-483f588e5f424fc9865733e2
    resource: repo://slavik_bot/benchmark_suite.py
  - id: openwiki-source-cfae25a978c2e119c6290357
    resource: repo://slavik_bot/llm_base.py
  - id: openwiki-source-ecb8082a81e0afec2f4f5586
    resource: repo://slavik_bot/llm_images.py
  - id: openwiki-source-3c91b4c5e8df0d3907db7106
    resource: repo://slavik_bot/llm_safety.py
  - id: openwiki-source-7a259b04520569651b2b2817
    resource: repo://slavik_bot/media_gate.py
  - id: openwiki-source-c03cb24f0b2abc71c7fdd229
    resource: repo://slavik_bot/media_utils.py
  - id: openwiki-source-fa414a7570aa2169b5f8beba
    resource: repo://slavik_bot/ref_engine.py
  - id: openwiki-source-bbeb6b5bce0089696f8fe2ec
    resource: repo://slavik_bot/reference_plan.py
  - id: openwiki-source-df37e768100836f89312588f
    resource: repo://slavik_bot/tool_domains/batch_helpers.py
  - id: openwiki-source-2634c28d2e6587b408b02aaa
    resource: repo://slavik_bot/tool_domains/dispatch.py
  - id: openwiki-source-a6578e239e73e6aef47a2645
    resource: repo://slavik_bot/visual_fragments.py
  - id: openwiki-source-b13cb14ebe3585068d04ba8d
    resource: repo://slavik_bot/visual_identity.py
generated: { by: "antigravity", at: "2026-12-31T09:33:03.570Z" }
---

# Визуальный контур: RefEngine, арты, TurnAlbum, Visual QA и безопасность медиа

При уточнении и отмене задания проверяется право действовать от имени инициатора. Проверяйте сценарий, в котором участник той же группы пытается изменить чужой заказ.

В v34.4 при совпадении подписи с расшифровкой QA отдельная полоса не нужна. Если полоса не сформирована, возможна отправка текста отдельно. Отмена и уточнение используют разные пути проверки адресата. Для проверки прав тестируйте оба пути в одном чате от разных участников.


Terra выбирает действия и окончательный ответ. GLM Flash предлагает подачу, GLM 5.4 помогает с творческой задачей или догадкой.

---

## Текст и точные правки в v28

Укажи оригинал, текущую версию и расположение изменяемой детали в `ref_notes`. Для отдельной дословной подписи под обычным изображением передай `generate_art(exact_caption=…)` без дублирования текста в художественном запросе. Если модель поменяла только кавычки или пробелы и соответствующий фрагмент в сообщении единственный, берётся исходный текст. После визуальной проверки сцены и последних уточнений Pillow добавляет полосу с текстом и проверяет PNG. Если надпись не помещается или шрифт не поддерживает символ, операция возвращает ошибку. При правке заказа поле можно обновить до начала доставки. Текст внутри самой сцены по-прежнему рисует модель.

Техническую доставку, проверку сцены и реакцию заказчика сравнивай в [журнале хода](./telegram-turn-lifecycle.md).

## Сравнение вариантов в v16

Для новой сцены GLM может предложить идеи композиции. Художник получает заказ, контекст, описания и доступные пиксели. Для референса из чата он может выбрать прямоугольник персонажа. При правке исходной работы автоматическое кадрирование отключено. Если повторная проверка недоступна или видит проблему, Славик получает оба варианта и может оставить первый. В [телеметрии](./observability-exams-and-ai-reviewer.md) сохраняются миниатюры, контрольные суммы и замечания. Выбор картинки и подтверждение её доставки проверяются отдельно.

## Сквозная последовательность: от запроса арта до доставки в Telegram

```mermaid
sequenceDiagram
    autonumber
    participant USR as Участник чата
    participant TOOL as ToolExecutor (generate_art / refs)
    participant REF as RefEngine 2.0 (ref_engine.py)
    participant Q as QuotaManager
    participant ART as ArtPipeline (art_pipeline.py + art_* слои)
    participant LLM as LLMClient (LLMImages и LLMVision)
    participant GATE as MediaEgressGate (media_gate.py)
    participant PACK as SlavikStickerPackManager (@Stickers)
    participant SEND as AntiBanSender → Telegram

    USR->>REF: Фото или стикер, описание и локальные наблюдения
    USR->>TOOL: «Нарисуй [персонаж/участник] в сцене X»
    opt Нужны проверенные референсы
        TOOL->>Q: peek_art_remaining() (read-only pre-flight баннер при 0 квоте)
        TOOL->>REF: deep_visual_search(query, on_image_text, precision='strict')
        REF->>REF: Visual Entity Registry + FTS5 (caption/ocr/visual) + Tesseract OCR + стикерпаки
        REF->>LLM: Сверка пикселей и именных плашек
        LLM-->>REF: EXACT_MATCH | CAPTION_ONLY_TRAP | WRONG_CHARACTER | FANART
        REF-->>TOOL: Верифицированные media_id / файлы (+ discovered_vault_ids)
    end
    TOOL->>Q: check_and_consume('art', skip_cooldown для батча в 1 ходе)
    Q-->>TOOL: allowed=True
    TOOL->>ART: Постановка фоновой задачи ArtJob + резерв слота в TurnAlbum (до 6 за ход)
    ART->>LLM: run_prompt_master() + сбор аватарок/рефов (при no_refs=False)
    ART->>LLM: generate_image(prompt, ref_images) — фильтр самой модели (Ст. 6)
    LLM-->>ART: img_bytes, mime
    opt visual_qa_enabled == '1'
        ART->>LLM: Сверить с исходным заказом и референсами
        LLM-->>ART: Замечания для решения Славика
    end
    opt as_sticker=True
        ART->>ART: convert_image_to_sticker_webp() (512x512 RGBA + die-cut обводка)
        opt allow_nsfw=False
            ART->>PACK: add_sticker() через @Stickers (авто-перекат свыше 118 стикеров)
            PACK-->>ART: InputDocument из официального пака
        end
    end
    ART->>SEND: TurnAlbum.fulfil() → единый альбом / send_file_safe() + trigger_kind='art_bg' + bot_version
```

---

## Как появляется визуальная карточка

Обычный анализ фотографии или стикера может вернуть описание и отдельные наблюдения по подписанным героям. Для каждого сохраняются источник, место на кадре и внешность. При поиске старого оригинала есть второй путь через сверку плашки на пикселях. Результат сопоставления остаётся наблюдением. Ошибка чтения мелкого имени возможна. Сходные написания выдаются отдельно, без слияния.

В [памяти чата](memory-3-and-graph.md) хранятся ссылки на сообщения. Славик может сравнить несколько изображений через `chat_inspect_image`. Действия `media_vault` включают `looks`, `learn_look` и `forget_look`. В [диалоге](telegram-turn-lifecycle.md) учитываются характерные черты, а в арт-директоре также исходный заказ и роли референсов. Одежду из отдельного кадра нельзя автоматически считать постоянной.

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
6. **Умная интеграция с `ToolExecutor` (`tool_domains/dispatch.py#L567-L855`, `#L1402`):**
   - `find_chat_references` делает read-only pre-flight проверку `peek_art_remaining()` и регистрирует найденные сейф-ID в `ToolContext.discovered_vault_ids`.
   - `chat_inspect_image` поддерживает явные `media_id` / `media_ids` и `message_ids` (до 6 изображений контакт-листом за 1 Vision-вызов), а инструкцию детального аудита осей/легенд подмешивает только для графиков.

---

## Загрузка медиа без ловушек и разбор видео/GIF (`slavik_bot/media_utils.py`)

- **Защита от `thumb=-1` (`PhotoStrippedSize`):** Telethon по умолчанию может отдать микро-превью 40×30 пикселей. `download_best_visual()` выбирает максимальное доступное качество фото/стикера.
- **3-кадровый контактный лист для видео и GIF (`extract_video_keyframes_sheet`):** для GIF использует быстрый чистый Pillow (начало / середина / финал), для видео — `ffprobe` + `ffmpeg`, склеивает до 3 подписанных кадров в один JPEG (`_build_keyframes_contact_sheet`) и формирует компактную шапку метаданных (`[Видео/GIF: WxH, длительность, fps, кодек, КБ, звук]`), чтобы Vision-модель видела динамику ролика за 1 вызов.

---

## Генерация артов, мульти-арт `TurnAlbum` и Visual QA (`art_pipeline.py`, слои `art_base` / `art_core..art_submit`, `art_run_stages.py`, `album_batch.py`)

### Модульная структура `ArtPipeline` (v40.5 W4)
`slavik_bot/art_pipeline.py` — тонкий фасад (13 строк), реэкспортирующий все публичные и приватные символы из `art_base.py` и собирающий `class ArtPipeline(ArtSubmit, ArtSync)` поверх 9 плоских наследуемых слоёв: `art_core.py` (`ArtCore`), `art_originals.py` (`ArtOriginals`), `art_references.py` (`ArtReferences`), `art_director.py` (`ArtDirector` — содержит `run_prompt_master`), `art_qa.py` (`ArtQa`), `art_runner.py` (`ArtRunner` — 99-строчный оркестратор `_run_job`), `art_stickers.py` (`ArtStickers`), `art_sync.py` (`ArtSync`) и `art_submit.py` (`ArtSubmit`). Семь этапов `_run_job` вынесены в `slavik_bot/art_run_stages.py` с типизированным состоянием `ArtRun` (`slavik_bot/art_run_state.py`, `slots=True, repr=False`).

### Основные этапы `ArtPipeline._run_job()` (`art_runner.py`, `art_run_stages.py`)
1. **Сбор контекста, раскладка участников, изоляция `community`-лора и Prompt Master (`run_prompt_master`, `art_director.py#L88-L397`):**
   - При `no_refs=True` все референсы очищаются, пропускаются `extract_requested_participants` и `pre_art_research`, а в отчёте фиксируется `Без единого референса (no_refs)`.
   - При сборке референсов `ReferencePlan.layout` учитывает возможности выбранного маршрута. В старом интерфейсе раскладки `MAX_ART_PARTICIPANTS` вычисляется как три листа по шесть аватарок.
   - **Style / Framing Lock (`art_director.py#L225-L234`):** при продолжении серии по референсу или запросе «в стиле рефа» Prompt Master строго сохраняет плотность рендера, освещение, глубину теней, толщину линий и естественную крупность плана референса (не упрощает до плоского мультяшного контура и не отодвигает камеру в далёкий полный рост, если человек этого не просил).
   - **Точная геометрия рук и контактов (`art_director.py#L235-L244`):** для каждой видимой руки указываются `left`/`right`, непрерывная линия рукав → запястье → ладонь/тыльная сторона и сторона большого пальца; при ведении под руку/объятии согласуются расположение героев слева/справа в кадре и порядок перекрытия рук (кто спереди, кто сзади).
   - Роли приложенных референсов передаются явно через `REFERENCE INDEX` (`EDIT MODE` vs `NEW SCENE`, `art_run_stages.py#L240-L265`), а все запросы лора внутри `ArtPipeline` используют строго `kind="community"`.
2. **Генерация (Ст. 6 Конституции), Visual QA с хиральностью кистей, `in_place` ремонт и поздние уточнения (`art_qa.py`, `art_run_stages.py`, `art_submit.py`):**
   - Локальные текстовые и визуальные NSFW-фильтры в арт-пайплайне сняты — действует встроенный фильтр самой модели генерации, а её отказы возвращаются честно.
   - **`visual_qa_check()` (`art_qa.py#L130-L150`):** прослеживает обе руки каждого героя, считает пальцы и отдельно проверяет **хиральность кисти** (правильная сторона большого пальца, отсутствие «левой кисти на правой руке» или вывернутого запястья) как `severity="critical"`.
   - При замечаниях `ask_slavik_about_art()` (`art_review.py`) получает картинку, исходный заказ и миниатюры рефов (`art_run_stages.py#L430-L470`); при выборе перерисовки поддерживаются `repair_mode="in_place"` (точечная правка поверх первого кадра в `edit_mode=True` с сохранением композиции/стиля) и полная перерисовка (`redraw`). Пропуск повторной проверки (`qa_skipped`) фиксируется как `verified=None` в `art_evidence.variant()` (`art_run_stages.py#L620-L645`) и не засчитывается как успешная проверка.
   - Поздние уточнения во время генерации обрабатываются через `attach_clarification_to_active_job()` (`art_submit.py#L80-L145`) и `_drain_late_clarifications()` без ложного перехвата новых независимых заказов (`is_fresh_standalone_order`).
   - Визуальная память концептов (`art_evidence.py`, настройка `art_concepts_enabled`) и опциональные ночные уроки артов (`art_lessons.py`, `/слартопыт` и настройка `art_lessons_enabled` в веб-панели) сохраняют и учитывают опыт удачных/неудачных работ.
3. **Единый альбом на ход — `TurnAlbum` (`slavik_bot/album_batch.py#L46-L206`):**
   - До 6 вызовов `generate_art` и последующие `send_web_image` в одном ходе резервируют слоты в `TurnAlbum` и уходят одним нативным Telegram-альбомом в порядке вызовов.
   - Переходы состояния слотов `"ready" → "sending"` и проверка `flushed` полностью защищены `self._lock` (исключена гонка double-send между `fulfil()` и `_straggler_timer()`), а сетевая отправка идёт вне блокировки.
4. **Обработка стикеров, устойчивость и телеметрия (`art_stickers.py`, `art_submit.py`, `art_sync.py`, `art_run_stages.py`):** `convert_image_to_sticker_webp()` с проверкой периметра, `slice_sticker_sheet()` 2×2/3×2, `drain_active_jobs()` / `resume_interrupted_jobs()`, `generate_sync()` выровнен с `_run_job()`, а трейсы `art_delivered` / `sticker_set_delivered` помечаются `trigger_kind="art_bg"` и `bot_version=get_bot_version()`.

### Известная регрессия: Toster `#744472` (`EXPLICIT REFERENCE USAGE DIRECTIVES`)
Сценарий `art_regression_744472` в `benchmark_suite.py` проверяет, что заголовок `EXPLICIT REFERENCE USAGE DIRECTIVES` проходит `is_nsfw_prompt`. Эта функция из `llm_base.py` используется при проверке веб-запросов. В [клиенте моделей](./llm-models-and-voice.md) за генерацию отвечает `LLMImages.generate_image` со встроенным фильтром модели. Для проверки загруженного медиа есть отдельный метод `LLMSafety.check_image_safety`.

---

## Официальный стикерпак Славика (`slavik_bot/sticker_pack.py`)

`SlavikStickerPackManager` автоматизирует диалог с официальным ботом Telegram `@Stickers` под `asyncio.Lock`:
- **Два пака:** статический (`Стикеры Славика`, перекат в `#2`, `#3` при достижении `MAX_STICKERS_PER_PACK = 118` из лимита 120) и видео-пак (`Видео-стикеры Славика`, перекат при `MAX_VIDEO_STICKERS_PER_PACK = 48` из 50).
- **Подготовка (`prepare_sticker_png_for_bot`):** строго `<=512×512` RGBA (одна сторона ровно `512`) и `<=500 КБ` (PNG или fallback WebP).
- **Строгий diff против `before_ids`:** после загрузки перечитывает `GetStickerSetRequest` и берёт только реально добавленный документ (`added_only[-1]`), сохраняет его `InputDocument` в локальную таблицу стикеров — благодаря этому стикер отправляется в чат как кликабельная часть пака («Добавить стикерпак»).
- **Защита публичного пака от 18+:** при `allow_nsfw=True` сгенерированные стикеры отправляются **отдельным WebP-файлом** и **не добавляются** в публичный стикерпак Славика (`art_run_stages.py#L740-L756`, `art_stickers.py#L295-L320`).

---

## Fail-Closed шлюз безопасности медиа (`slavik_bot/media_gate.py`)

`MediaEgressGate` — единая контрольная точка для всех исходящих и сохраняемых в Медиа-сейф изображений, GIF и видео:

1. **Определение реального типа по magic bytes (`sniff_media_kind`):** не доверяет расширению файла (распознаёт JPEG, PNG, WebP, GIF, BMP, TIFF, MP4/MOV `ftyp`, WebM/MKV `EBML`, AVI, FLV). Невизуальные файлы (`other`) пропускает.
2. **Двухуровневый постоянный кэш в SQLite (`media_safety_cache`) с изоляцией 18+ режима:**
   - в SFW-режиме (`allow_nsfw=False`): точный `SHA-256` байтов + **64-битный перцептивный `dHash`** (`DHASH_MAX_HAMMING = 4`, только для статических однокадровых картинок — никогда не одобряет GIF/видео по первому кадру!);
   - в 18+ режиме (`allow_nsfw=True`): ключ кэша изолируется суффиксом `f"{sha}:nsfw=1"` с пустым `dhash=""` (`media_gate.py:197-205, 267-269`), чтобы взрослые арты, прошедшие проверку красных линий в 18+ чате, никогда не отравляли SFW-кэш и `dHash`-пул.
3. **Многокадровая проверка анимаций и видео:**
   - для GIF/WebP `LLMClient.check_image_safety(..., allow_nsfw=...)` проверяет до 4 кадров;
   - для видео `extract_video_frames()` (`media_gate.py#L98-L171`) извлекает через `ffprobe`/`ffmpeg` до 4 равномерных кадров (с аккуратным `proc.kill()` при `CancelledError`/таймауте; если на длинном видео удалось достать `< 2` кадров — **жёсткий fail-closed блок** `video_decode_failed`).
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
- `MediaEgressGate` применяет 64-битный `dHash` (Хэмминг `<= 4`) строго к статическим SFW-изображениям, для 18+ режима изолирует кэш ключом `sha256:nsfw=1` (без `dHash`), требует `>= 2` кадров для видео (`fail-closed`) и в `v10.3` проверяет также все элементы `send_album` из песочницы (`sandbox_bridge.py#L745-L785`).
- Для генерации артов (`ArtPipeline` и `visual_qa_check`) в соответствии со Ст. 6 Конституции локальные NSFW-фильтры сняты в пользу встроенных фильтров самой модели-генератора, при этом в `allow_nsfw=True` чатах стикеры по-прежнему не добавляются в публичный стикерпак Славика.

### Наблюдения и техдолг
- После модульного разреза `v40.5 W4` монолит `slavik_bot/art_pipeline.py` (5 869 строк) разбит на 13-строчный фасад, `art_base.py`, 9 плоских наследуемых слоёв (`art_core..art_submit`) и 7 этапов `_run_job` в `art_run_stages.py` с состоянием `ArtRun` (`art_run_state.py`), без изменения поведения и контрактов.

### Рекомендации
- Регулярно следить в телеметрии за счётчиком `caption_traps_caught` в `ref_deep_search` и событиями `art_safety_block`: они показывают, сколько ложных референсов отбил RefEngine 2.0 и как отрабатывает пиксельный фильтр в обоих режимах.

### Поиск похожих фрагментов

Для рисованного или игрового персонажа Vision может вернуть рамку `box` в координатах от 0 до 1000. При сохранении подтверждённой подписи вместе с наблюдением записываются сетка цветов и гистограмма. Удаление наблюдения удаляет признаки. Автопортреты с `kind=self` в индекс фрагментов не входят.

```mermaid
flowchart LR
    A[Подписанный персонаж] --> B[Рамка и цвета]
    B --> C[Индекс чата]
    D[Фрагмент запроса] --> E[Сравнение]
    C --> E
    E --> F[Кандидаты и ссылки на оригиналы]
```

В `media_vault` действие `similar` сравнивает фото по `message_id` или выделенную рамку с последними 4000 доступными фрагментами других сообщений этого чата. Расстояние характеризует цвет и композицию. Для проверки личности персонажа модель может сравнить оригиналы. Старые текстовые наблюдения доступны через `looks`. Автор или владелец может уточнить персонажа и добавить рамку через `learn_look`. Ошибочная рамка при таком исправлении оставляет прежнее наблюдение на месте.
