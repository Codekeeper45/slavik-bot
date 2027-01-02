---
type: "Механизм"
title: "Визуальные референсы, арт-пайплайн v2.3 и безопасность медиа"
description: "Уровень 3: RefEngine 2.0, ArtPipeline v2.3 (composite delivery_spec, review_calls, автопромоушн визуальных форм, доски 2×3 до 96 рефов), нативные арт-платформы ArtStation/DeviantArt/Pixiv/Konachan, индекс дедупликации chat_visual_index (SHA-256/URL/dHash), multi-album send_web_image (до 20 URL + ProjectTarget), Tenor HTML fallback, GIF→MP4 и 18+ MediaEgressGate."
tags:
  - art-pipeline
  - art-platforms
  - visual-dedup
  - turn-album
  - visual-qa
  - ref-engine
  - stickers
  - media-safety
  - vision
  - ocr
verified:
  - by: openwiki/0.9.0
    at: 2027-01-02T09:39:16.954Z
sources:
  - id: openwiki-source-fae10794006dd716e2af122e
    resource: repo://slavik_bot/album_batch.py
  - id: openwiki-source-20f98711fe512d90bf7a9bc2
    resource: repo://slavik_bot/art_base.py
  - id: openwiki-source-4671e0e4c9a64f979e12498e
    resource: repo://slavik_bot/art_comic_page.py
  - id: openwiki-source-df92d36cc9b4807c8b7b8396
    resource: repo://slavik_bot/art_diff.py
  - id: openwiki-source-fd685ed37d15658837fb9ba7
    resource: repo://slavik_bot/art_director.py
  - id: openwiki-source-73ed4738415567742ecde264
    resource: repo://slavik_bot/art_evidence.py
  - id: openwiki-source-ccef6906c549419a97765d0a
    resource: repo://slavik_bot/art_journal.py
  - id: openwiki-source-63c4977fd540243b21a63b19
    resource: repo://slavik_bot/art_pipeline.py
  - id: openwiki-source-4dd31c73d894f9ea2e494340
    resource: repo://slavik_bot/art_platforms.py
  - id: openwiki-source-2ef5ad88d71fd26a9956c93e
    resource: repo://slavik_bot/art_qa_regions.py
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
  - id: openwiki-source-73f7a12065d58aae8a605acb
    resource: repo://slavik_bot/art_spec.py
  - id: openwiki-source-5c74030922f0e3cb3234ac1f
    resource: repo://slavik_bot/art_stickers.py
  - id: openwiki-source-6eb8a7ac13f25e41428f8ce2
    resource: repo://slavik_bot/art_submit.py
  - id: openwiki-source-483f588e5f424fc9865733e2
    resource: repo://slavik_bot/benchmark_suite.py
  - id: openwiki-source-cefd92b41a24bed21929f0c3
    resource: repo://slavik_bot/db_vault.py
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
  - id: openwiki-source-c2aec39f04679a15d1ec9053
    resource: repo://slavik_bot/reference_boards.py
  - id: openwiki-source-bbeb6b5bce0089696f8fe2ec
    resource: repo://slavik_bot/reference_plan.py
  - id: openwiki-source-df37e768100836f89312588f
    resource: repo://slavik_bot/tool_domains/batch_helpers.py
  - id: openwiki-source-2634c28d2e6587b408b02aaa
    resource: repo://slavik_bot/tool_domains/dispatch.py
  - id: openwiki-source-4d15b67b693d1461968c638a
    resource: repo://slavik_bot/tool_domains/web_suite.py
  - id: openwiki-source-d2fee580b7705edc07a28094
    resource: repo://slavik_bot/tools.py
  - id: openwiki-source-5f615f9b95ab5bcce7ec2c86
    resource: repo://slavik_bot/video_studio.py
  - id: openwiki-source-a6578e239e73e6aef47a2645
    resource: repo://slavik_bot/visual_fragments.py
  - id: openwiki-source-b13cb14ebe3585068d04ba8d
    resource: repo://slavik_bot/visual_identity.py
generated: { by: "antigravity", at: "2027-01-02T09:39:16.954Z" }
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

### Модульная структура `ArtPipeline` и архитектура v2.1–v2.3
`slavik_bot/art_pipeline.py` — тонкий фасад (13 строк), реэкспортирующий публичные и приватные символы из `art_base.py` и собирающий `class ArtPipeline(ArtSubmit, ArtSync)` поверх 9 плоских наследуемых слоёв (`art_core.py`, `art_originals.py`, `art_references.py`, `art_director.py`, `art_qa.py`, `art_runner.py`, `art_stickers.py`, `art_sync.py`, `art_submit.py`), 7 стадий `_run_job` в `art_run_stages.py` с состоянием `ArtRun` (`art_run_state.py`) и специализированных модулей:
- **`slavik_bot/art_spec.py`** — версионируемая спецификация `ArtSpecV2`, `ParentArtState` (включая `observed` — что QA реально подтвердила на отправленной версии `delivered = first|repair|composite|clarification` — и `scene`), перенос внешности нетронутых и не упомянутых героев через цепочки правок `inherit_cast()`, переименование устаревших номеров `Image #N` родительского плана `past_ref_names()` / `rename_past_refs()` и единая сборка промпта художника `compose_render_prompt()` (в новой сцене одна строка `CAST` на героя без дублирования, в `edit_mode` — чистая дельта без `CAST`/`GROUPS`).
- **`slavik_bot/art_context.py`** — `collect_reference_event_context()` и `visual_forms_context()`: подгружает реальные соседние реплики вокруг явно выбранных референсов (включая разрешённые общие группы при заказе из ЛС) и зафиксированные визуальные формы участников (`art_visual_forms`).
- **`slavik_bot/art_diff.py`** — `edit_zones()` и `measure_edit()`: отделяет реальные локализованные зоны правок (`A`/`B`/`C`) от глобального шума VAE-перекодирования (`shift ~8–12/255`), либо честно помечает полную перерисовку (`full_repaint=True` при `shift >= 40`).
- **`slavik_bot/art_journal.py`** — контекстные попытки `attempt`/`render_attempt`/`qa_attempt`, сборка `delivery_spec()` и синхронизация стадий `sync_job_state()` в `art_job_state`.
- **`slavik_bot/art_qa_regions.py`** — сравнение ДО/ПОСЛЕ по реальным зонам `build_before_after_roi_crop()`, хирургический композитинг `composite_local_edit()`, позонная склейка `take_zones()` (берёт из ремонта только выбранные зоны `A/B/C`, сохраняя остальной кадр попиксельно из первого варианта с `outside shift = 0.0`) и пост-нарезочная инспекция WebP-стикеров `inspect_sliced_stickers()`.
- **`slavik_bot/art_comic_page.py`** — сборка 2–6 отдельных кадров в единую страницу комикса (`assemble_comic_page`) с рамками, отступами, подписями и нормализованными координатами панелей.

### Основные этапы `ArtPipeline._run_job()` (`art_runner.py`, `art_run_stages.py`)
1. **Сбор контекста, безлимит референсов, `ParentArtState` и Art Director 2.2 (`art_references.py`, `art_director.py`, `reference_plan.py`, `reference_boards.py`):**
   - Число логических референсов Славика не ограничено искусственным потолком; `ReferencePlan` пакует их по физическим входам модели (`row` по 2–3 для `<= 48` рефов и `grid2x3` по 6 клеток `640px` до **96 рефов** / **91 реф** в правке на high-res маршрутах `gpt-image-2.6`), а `compile_reference_text()` переводит ссылки `Image #N` отдельно для рендера, локального `in_place` ремонта и QA №2.
   - Мелкие референсы (`max(w, h) < 512px`) автоматически увеличиваются до `768px` функцией `prepare_small_ref_for_vision()` (`art_base.py`) с нейтральной пометкой исходного размера для обоих зрительных контуров — и директора, и Visual QA. Кропы групповых рефов используют чисто пиксельный порог (`>= 64px` по короткой стороне) через `crop_with_facts()` (`art_evidence.py`) с записью фактов в `plan["reference_crops"]`.
   - При адресации референсов из ЛС и групп используется пара `(chat_id, msg_id)` с единой дедупликацией аватаров (`user_id`/`photo_id`/`sha256`), а публичная подпись (`format_art_refs_caption`) строит `t.me/` ссылки строго по исходному `chat_id` каждого рефа с учётом прав чата.
   - При `edit_mode=True` полный `ParentArtState` (`cast`, `observed`, `chain_spec`, `scene` с переименованными прошлыми рефами) загружается **до** вызова `run_prompt_master()`, а подпись базы `Image 1` в `art_references.py` больше не дублирует простыню старого плана. Директор возвращает компактный `cast` (в правке — только новых и изменённых героев; остальных с полным `look` переносит `inherit_cast()`) и актуальные действующие требования `standing` (отменяющие устаревшие пункты прошлой правки без потери истории `chain_spec` в БД).
   - **Скорость и параллельная подстраховка `first_plan(after=60s)`:** директор всегда работает на `reasoning_effort="medium"` и `max_tokens=9000`; если основная модель (`gpt-6.3-astra`) молчит 60 с, `first_plan()` параллельно запускает следующую модель (`gpt-6.1-terra`) без обрыва первой и берёт первый готовый валидный план (журнал в `director_hedge_log`).
   - **Сохранность оригинала, Style / Framing Lock и геометрия рук (`art_director.py`):** при отсутствии просьбы менять стиль/пропорции сохраняется оригинальный облик персонажей с рефов; для сложных хватов и контактов указываются `left`/`right`, непрерывная 3D-цепочка и положение большого пальца; мимика задаётся в каждом кадре/панели, а не замораживается в `cast.look`. Роли приложенных рефов оформляются через `REFERENCE INDEX`.
2. **Генерация, модерация как выбор Славика, Visual QA 2.2 и постоянный просмотр Славиком (`art_qa.py`, `art_review.py`, `art_run_stages.py`):**
   - Локальные текстовые и визуальные NSFW-фильтры в арт-пайплайне сняты — действует встроенный фильтр самой модели генерации; отказы и отброшенные параметры (`mask_rejected_by_provider`) фиксируются честно в `RenderReceipt`. При `ImageModelSafetyRefusal` на первом рендере `ask_slavik_about_moderation()` передаёт Славику дословный факт отказа, и он сам выбирает одну пересборку плана (`replan` с его направлением) или честный ответ в чат (`abort`) без скрытой цензуры в коде.
   - **`visual_qa_check()` (Visual QA 2.2):** в `edit_mode` использует `measure_edit()` + `edit_zones()` — отсекает до LLM только 100% попиксельную идентичность (`exact_pixel_match=True`), строит увеличенные полосы `BEFORE | AFTER` по реальным зонам изменений (без уменьшающей сетки 2×2 на квадратах), проверяет смысл (`order_check`, точное число только из слов человека), закреплённые детали с рефа (`ref_details: in_place|missing|detached`), состав (`cast_audit`), хиральность кистей и мимику по панелям. Тяжесть определяет сам проверяющий (`anatomy_observations: defect` поднимает тревогу только при пустом `defects`); слепая Фаза B по умолчанию выключена (`enable_phase2=False`). Все находки складываются структурированно с номерами `f1..fN` в `report_out["findings"]`. При сетевой ошибке проверки выставляется честный статус `unverified` (никогда не `OK`).
   - **Постоянный просмотр Славиком перед отправкой (`ask_slavik_about_art()`, `art_review.py`, `art_run_stages.py`):** Славик смотрит на **каждую** готовую картинку (при `visual_qa_enabled == '1'` и не `qa_skipped` — даже когда Visual QA вернула `ok=True`), получая заказ, замысел (`intent` + `staging`), все пронумерованные `findings` без обрезки и императивов, реальные зоны `edit_zones`, миниатюры рефов (768px) и нейтральный факт времени (`elapsed_sec / 300s`). Поддерживает `fix_ids`, `dismiss`, `intent_change` (переопределяет старый план для QA №2 с адресной оценкой `repair_eval: fixed|remains|worse` и `regressions`), режимы `in_place`, `redraw`, `crop` (порог `>= 25%` площади действует только для `crop`, не блокируя малые зоны `local_composite`), а при сравнении до/после — `original=True` или позонную склейку `take_zones: ["A"]` (`delivered="composite"`). Пропуск повторной проверки (`qa_skipped`) фиксируется как `verified=None` и `qa_status="unverified"`.
   - Поздние уточнения обрабатываются через `attach_clarification_to_active_job()` и `_drain_late_clarifications()` с обязательной повторной проверкой новой ревизии.
3. **Единый альбом, Post-slice Sticker QA и устойчивое восстановление (`album_batch.py`, `art_stickers.py`, `art_submit.py`):**
   - До 6 вызовов `generate_art` за ход объединяются в `TurnAlbum` с защитой от гонок `self._lock`.
   - После нарезки листа стикеров `slice_sticker_sheet()` запускается `inspect_sliced_stickers()` (метрики краёв и альфы + визуальная проверка контакт-листа WebP до загрузки в `@Stickers` с одной автоперерезкой при обрывках соседних тайлов).
   - `resume_interrupted_jobs()` (`art_submit.py`) дедуплицирует по `execution_key`/`job_id`, сохраняет исходный `job_id` при рестарте (многостраничные серии с общим `reply_to_msg_id` не схлопываются) и сверяется с `art_job_state`, чтобы уже доставленные арты не отправлялись повторно. Кэш нативных оригиналов расширен до 250 файлов / 500 МБ.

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
5. **18+ сквозная передача и fallback при `PROHIBITED_CONTENT` (`v43`, `tools.py`, `llm_safety.py`):** `ToolExecutor._assert_media_safe()` передаёт `allow_nsfw=bool(self.ctx.chat.get("allow_nsfw", 0))` в `MediaEgressGate.assert_safe()`. Когда первичный `google/gemini-decision-2` возвращает непрозрачный `PROHIBITED_CONTENT` на аниме/фан-арт, `LLMSafety.check_image_safety()` не отклоняет картинку вслепую, а делегирует проверку fail-closed резервной vision-модели.

---

## Поиск фан-артов, визуальная дедупликация чата, мульти-альбомы и GIF/Tenor (`v43`)

1. **Нативные арт-платформы (`slavik_bot/art_platforms.py`, `social_media.py`, `web_fetcher.py`):**
   - `artstation_image_search()` и `konachan_image_search()` добавлены в провайдеры `web_image_search` по умолчанию (`zerochan_image_search()` доступен явным opt-in из-за нестабильного TLS на провайдере Кубика).
   - `resolve_art_platform_url()` выполняет быстрый JSON/oEmbed-резолв DeviantArt, ArtStation, Pixiv (`ajax/illust/<id>`) и Zerochan с извлечением `author`, `author_url`, `work_url` и `title` до запуска медленного `gallery-dl` (в `web_fetcher.download_gallery_items`), а `host_download_semaphore()` и `social_download_headers()` обеспечивают троттлинг и корректный `Referer` для арт-CDN (`i.pximg.net`, `wixmp.com`, `artstation.com`, `ngfiles.com`).
2. **Единый индекс дедупликации `chat_visual_index` (`db_schema.py`, `db_vault.py`, `tg_media.py`, `web_suite.py`):**
   - Каждое входящее фото/стикер и каждое отправленное ботом веб-фото, арт или файл-картинка записывается через `record_chat_visual()` с `sha256`, `dhash`, `canonical_url`, `work_url` и `author`.
   - `check_chat_visual_duplicate()` сверяет кандидатов по `sha256`, URL и перцептивному `dHash` (Хэмминг `<= 5`) одновременно по `chat_visual_index` и `media_vault`, а `check_chat_urls_seen()` помечает уже виденные ссылки в выдаче `web_image_search` без скачивания.
3. **Мульти-альбомы `send_web_image` (до 20 URL) и стейджинг в проектах (`web_suite.py`):**
   - `_do_send_web_album()` принимает до **20 URL** и автоматически режет их на последовательные Telegram-альбомы по `<= 10` фото, фиксируя все отправленные картинки в `chat_visual_index`.
   - Внутри фонового проекта (`ProjectTarget`) `_stage_web_images_in_project()` сохраняет проверенные веб-картинки в `ArtifactRegistry` через `stage_bytes()` с метаданными автора и источника вместо ошибки отсутствия Telegram-цели.
4. **Tenor/Giphy HTML fallback и авто-конвертация GIF → MP4 (`video_studio.py`, `sandbox_bridge.py`):**
   - При отказе `yt-dlp` на веб-страницах без расширения файла (`tenor.com/view/...`, `giphy.com/gifs/...`) `download_external_media()` переходит к шагу 4b (`backend="html_og_media"`), извлекая прямые `.mp4`/`.webm`/`.gif` из `og:video` и медиа-кандидатов HTML.
   - В `sandbox_bridge.py` анимированные `.gif`, отправляемые через `send_file`/`send_photo` без `as_document=True`, автоматически перекодируются в немой `faststart` H.264 `.mp4` (`as_gif=True`) для плавного воспроизведения в Telegram.
5. **Полировка журнала и визуальных форм ArtPipeline v2.3 (`art_journal.py`, `art_run_state.py`, `art_run_stages.py`, `art_director.py`, `art_qa.py`):**
   - `delivery_spec()` сохраняет `requested_model`, `input_manifest`, `reference_map` и `elapsed_ms` при локальном композитинге (`stage="composite"` — `local_composite`/`take_zones`), наследуя поля от родительского `render`/`repair`, хранит `run.gaps` в `plan["ref_gaps"]` без фиктивных биндингов, а `sync_job_state()` принимает `delivery_key` и `quota_state="consumed"`.
   - `ArtRun.review_calls` фиксирует каждый вызов `ask_slavik_about_art` в `observed_bundle["reviews"]`; после успешного рендера подтверждённые референсы автоматически промоутятся в `art_visual_forms` (`save_art_visual_form`), а доставленный арт попадает в `chat_visual_index`. Для вертикальных многопанельных комиксов директору и QA добавлен дефолт `2:3` (отклонение `2:3` vs `9:16` без явного требования соотношения не считается дефектом).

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
