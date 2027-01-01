"""ArtPipeline layer: ArtQa."""
from __future__ import annotations

from .art_base import (
    Any,
    Optional,
    _build_qa_quadrant_grid,
    _build_qa_zoom_crops,
    _extract_json_obj,
    _format_defect_location,
    _inspect_sticker_alpha_sync,
    asyncio,
    build_vision_fallback_chain,
    log,
    re,
)
from .art_core import ArtCore
from .art_diff import compute_image_diff
from .art_qa_regions import build_before_after_roi_crop, crop_fullres_regions, normalize_box


class ArtQa(ArtCore):
    async def visual_qa_check(
        self,
        img_bytes: bytes,
        mime: str,
        prompt: str,
        vision_model: str,
        allow_nsfw: bool,
        *,
        raw_request: str = "",
        checklist: Optional[list[str]] = None,
        ref_images: Optional[list[tuple[bytes, str]]] = None,
        ref_labels: Optional[list[str]] = None,
        ref_slots: Optional[list[int]] = None,
        ref_notes: str = "",
        edit_mode: bool = False,
        expected_people: Optional[list[str]] = None,
        unverified_people: Optional[list[str]] = None,
        readback: Optional[list[str]] = None,
        order_context: str = "",
        intent: str = "",
        is_sticker: bool = False,
        report_out: Optional[dict[str, Any]] = None,
        art_spec: Optional[Any] = None,
        diff_metrics: Optional[dict[str, Any]] = None,
        edit_box: Optional[Any] = None,
        mask_bytes: Optional[bytes] = None,
        enable_phase2: bool = True,
    ) -> tuple[bool, str]:
        """Visual QA 2.0: objective ImageDiff facts, structured order_check + CastAudit + per-panel observations,
        and balanced on-demand Phase B full-res zoom on comic panels / uncertain anatomy regions.
        Returns (ok, findings). Transport failures return (True, 'qa_skipped') -> caller marks status='unverified'."""
        from . import art_pipeline as _facade

        if readback is not None:
            readback.clear()
        checks = [str(c).strip() for c in (checklist or []) if str(c).strip()]
        refs = list(ref_images or [])
        labels = list(ref_labels or [])
        diff_dict: Optional[dict[str, Any]] = dict(diff_metrics) if isinstance(diff_metrics, dict) else None
        before_after_roi: Optional[tuple[str, bytes, str]] = None
        # Exact byte/pixel identity check for edit_mode: ONLY short-circuit before LLM when 100% pixel-identical!
        # Localized micro-edits (moustache, print removal, single letter) ALWAYS proceed to LLM with objective ImageDiff facts.
        if edit_mode and refs and refs[0][0]:
            if diff_dict is None:
                diff_obj = await asyncio.to_thread(
                    compute_image_diff, img_bytes, refs[0][0], target_box=edit_box, mask_bytes=mask_bytes
                )
                diff_dict = diff_obj.to_dict()
            if report_out is not None and diff_dict:
                report_out["diff_metrics"] = diff_dict
            if diff_dict.get("comparable") and diff_dict.get("exact_pixel_match") is True:
                log.warning("Visual QA exact pixel-identical NOOP_EDIT detected")
                return (
                    False,
                    "Правка не применилась — итоговая картинка попиксельно идентична исходнику (NOOP_EDIT) "
                    "|| FIX: Apply the requested visual edit decisively and clearly across the target region; "
                    "visibly redraw the affected area instead of returning the unchanged base image.",
                )
            roi_box = normalize_box(edit_box) or normalize_box(diff_dict.get("diff_bbox"))
            if roi_box is not None:
                bx1, by1, bx2, by2 = roi_box
                if (bx2 - bx1) * (by2 - by1) <= 0.50:
                    before_after_roi = await asyncio.to_thread(
                        build_before_after_roi_crop, img_bytes, refs[0][0], roi_box,
                        label="целевая зона правки" if edit_box is not None else "зона изменённых пикселей",
                    )
        sticker_alpha_note = ""
        sticker_missing_alpha = False
        if is_sticker:
            st_alpha = await asyncio.to_thread(_inspect_sticker_alpha_sync, img_bytes)
            if st_alpha.get("checked"):
                if st_alpha.get("has_alpha"):
                    sticker_alpha_note = (
                        f"ПРОГРАММНАЯ ПРОВЕРКА АЛЬФА-КАНАЛА: PNG уже имеет настоящий прозрачный фон (прозрачно {st_alpha['trans_pct']}%); "
                        "светло-серый цвет на превью — это подложка просмотра, НЕ считай его сплошным фоном и НЕ проси убрать серый фон; "
                        "не придирайся к узким внешним полям — пост-обработка сама добавит 24px отступа!\n"
                    )
                elif min(int(st_alpha.get("w") or 0), int(st_alpha.get("h") or 0)) >= 32 and not st_alpha.get("uniform_bg"):
                    sticker_missing_alpha = True
                    sticker_alpha_note = (
                        "ПРОГРАММНАЯ ПРОВЕРКА АЛЬФА-КАНАЛА: прозрачный фон ОТСУТСТВУЕТ (альфа-канал непрозрачный и фон неоднородный) — "
                        "обязательно отметь отсутствие прозрачного фона стикера в problems и поставь ok=false, severity=\"critical\"!\n"
                    )
        exp_p = [str(p).strip() for p in (expected_people or []) if str(p).strip()]
        unv_p = [str(p).strip() for p in (unverified_people or []) if str(p).strip()]
        ref_notes_q = re.sub(r"\s+", " ", str(ref_notes or "")).strip()[:6000]
        zoom_crops = await asyncio.to_thread(_build_qa_zoom_crops, img_bytes)
        quad_grid: Optional[tuple[str, bytes, str]] = None
        if not zoom_crops and not is_sticker:
            quad_grid = await asyncio.to_thread(_build_qa_quadrant_grid, img_bytes)
        extra_views: list[tuple[str, bytes, str]] = list(zoom_crops)
        if quad_grid is not None:
            extra_views.append(quad_grid)
        if before_after_roi is not None:
            extra_views.append(before_after_roi)
        diff_fact_note = ""
        if edit_mode and diff_dict and diff_dict.get("comparable"):
            d_parts = [
                f"глобально изменилось {float(diff_dict.get('global_changed_pct') or 0.0):.2f}% пикселей",
                f"макс. локальная разница (8×8 тайл) {float(diff_dict.get('peak_tile_diff') or 0.0):.1f}/255",
            ]
            if diff_dict.get("diff_bbox"):
                d_parts.append(f"diff_bbox={[round(float(v), 3) for v in diff_dict['diff_bbox']]}")
            if diff_dict.get("inside_changed_pct") is not None:
                d_parts.append(f"внутри целевой области {float(diff_dict['inside_changed_pct']):.1f}%")
            if diff_dict.get("outside_changed_pct") is not None:
                d_parts.append(f"снаружи целевой области {float(diff_dict['outside_changed_pct']):.1f}%")
            diff_fact_note = (
                "ОБЪЕКТИВНЫЕ ИЗМЕРЕНИЯ ПИКСЕЛЕЙ (ImageDiff — факты, не вердикт; микроправка усов/буквы/звезды законно меняет малую долю кадра): "
                + "; ".join(d_parts)
                + ".\n"
            )
        expected_cast_count = 0
        if isinstance(art_spec, dict):
            expected_cast_count = len(art_spec.get("cast") or [])
        elif art_spec is not None and getattr(art_spec, "cast", None):
            expected_cast_count = len(art_spec.cast)
        people_sys_rule = (
            "5) полнота группового портрета: посчитай людей/персонажей в кадре и сверь каждого со списком ожидаемых участников; "
            "если кого-то из списка забыли, склеили двух людей в одного или подменили другим — ставь ok=false и укажи, кто именно потерялся! "
            "Если по рефам сходство конкретного человека нельзя достоверно установить — честно запиши его в unverified_resemblance.\n"
            if exp_p
            else ""
        )
        qa_sys_msg = (
            "Ты — строгий и дотошный Visual QA проверяющий готовый арт перед отправкой. Изображение #1 — ПОЛНЫЙ РЕЗУЛЬТАТ. "
            + (
                f"Следующие {len(extra_views)} изображения — УВЕЛИЧЕННЫЕ ФРАГМЕНТЫ ТОГО ЖЕ РЕЗУЛЬТАТА (НЕ отдельные кадры и НЕ референсы — не считай текст и героев повторно! Используй их как лупу для проверки пальцев, глаз, лиц, лап, стыков и букв). "
                if extra_views
                else ""
            )
            + (f"Далее приложены {len(refs)} РЕФЕРЕНС(ОВ), которые получил генератор, с пометкой, что требовалось с них взять. " if refs else "")
            + "Сверь результат с запросом, со списком требований и с каждым референсом. "
            "Если найдёшь реальный артефакт или дефект — ОБЯЗАТЕЛЬНО опиши в `defects` ТОЧНО, ЧТО И ГДЕ ИМЕННО сломано (сектор [TL]/[TR]/[BL]/[BR] или верх/низ/лево/право/центр + конкретный персонаж/предмет/часть тела), чтобы модель-ремонтник смогла точечно исправить это место!\n"
            + (
                "Это ПРАВКА исходной картинки (РЕФЕРЕНС 1): ОБЯЗАТЕЛЬНО сравни РЕЗУЛЬТАТ с РЕФЕРЕНС 1 — проверь, что запрошенное изменение "
                "РЕАЛЬНО и наглядно применено и при правке НЕ появились новые артефакты (например лишние пальцы на ручке кружки или размазанные стыки)! "
                "Если дефект остался на месте или результат почти идентичен исходнику — СТРОГО ставь ok=false "
                "и в defects/repair_hint точно укажи, как исправленное место должно выглядеть чисто. "
                "СОХРАННОСТЬ СОСЕДЕЙ (ОБЯЗАТЕЛЬНО!): по очереди сравни КАЖДОГО НЕЗАТРОНУТОГО персонажа, его лицо, причёску, аксессуары "
                "(например повязку/маску/очки) и позу между РЕЗУЛЬТАТ и РЕФЕРЕНС 1 — если соседний персонаж превратился в клона другого героя, "
                "получил чужой аксессуар/маску или его лицо/одежда поплыли, СТРОГО ставь ok=false и severity=\"critical\"!\n"
                if edit_mode
                else ""
            )
            # Order of the questions matters. On the exam of 01.01 the cheap checker counted fingers and passed a feast with 12 guests of 20,
            # a 3D toaster instead of ink and a wide-awake cat that had to be falling asleep.
            + "СНАЧАЛА СМЫСЛ, ПОТОМ ТЕХНИКА. Посмотри на картинку глазами того, кто её заказал, и до любых пальцев заполни `order_check` (3–8 строк, от главного к мелочам): "
            "главное желание и шутка (читаются ли с одного взгляда), кто есть кто и сколько их, ключевое действие и жест, размер и пустота («почти всё небо», «маленькая фигурка»), названный стиль и цвет (заказан монохром — есть ли чужой цвет). "
            "`want` — что просил сам человек (его слова в `Что хотел человек`); `seen` — что на картинке на самом деле, как если бы заказа ты не знал. Он увидит это и скажет «не то» — `ok: false` и `severity: \"critical\"`; каждую такую строку повтори в `defects` с `how_to_fix`. "
            "Не вышла находка Славика или режиссёра, о которой человек не просил (акцентный цвет, куда смотрят глаза, кто к чему повёрнут), а шутка и сюжет всё равно читаются, — это `minor`. Вся картинка в другой технике, чем заказано (вместо туши 3D-рендер), — `critical`.\n"
            "Потом пошагово проверь КАЖДУЮ зону на реальные артефакты и дефекты (используй увеличенные фрагменты как лупу! НЕ останавливайся после первого найденного дефекта — пройди по ВСЕМ героям, в комиксе — по КАЖДОЙ панели отдельно (включая ноги, колени, позы и лица во 2–4 панелях, не только крупный план 1-й панели), КАЖДОЙ видной кисти (пересчитай пальцы на левой и правой руке отдельно), ВСЕМ животным (пересчитай все 4 лапы), ВСЕМ лицам/глазам и ВСЕМ надписям и запиши в `defects` КАЖДЫЙ найденный дефект!):\n"
            "1) анатомия, лица, животные и физика (Физическая 3D-анатомия ВСЕГДА главнее промпта генератора — даже если промпт просил показать конечность за телом, "
            "проход сквозь торс/броню или телепортация конечности на другую сторону тела = СТРОГО ok=false, severity=\"critical\"!): "
            "у КАЖДОГО персонажа по очереди проверь: "
            "(а) счёт конечностей и пальцев на КАЖДОЙ видимой кисти (левой и правой отдельно; ровно 2 руки от плеч до кистей и ровно 2 ноги от бёдер до колен и голеней — нет третьей руки, лишнего колена-петли, 5-сегментного узла Эшера; "
            "на крупных/видных раскрытых, поднятых или держащих предмет кистях — ровно 5 пальцев, НЕ 6+ и НЕ недосчёт 2–4 пальцев / «крабового щипка» и НЕ лишние фантомные кончики пальцев на обратной стороне ручки/предмета "
            "(недосчёт пальцев как defect применяй ТОЛЬКО к крупным плоским/раскрытым/растопыренным ладоням с явно сросшимися, лишними 6+ или явно сломанными/отсутствующими пальцами — "
            "НЕ бракуй ракурсные 3/4 кисти в перспективе, где 1–2 крайних пальца естественно уходят за ладонь или край силуэта, "
            "а также естественно расслабленные/покоящиеся кисти с мягко подвёрнутыми пальцами, если пальцы не сросшиеся, не 6+ и не выглядят явно сломанными, и ладонь ребром, где сомкнутые пальцы закрывают друг друга); "
            "у стилизованных мультяшных маскотов-нелюдей вроде антропоморфной сосиски/колобка естественно могут быть 4 мультяшных пальца, если 5 не просили явно; "
            "если сам пользователь прямо попросил необычное число пальцев или конечностей — уважай запрос и НЕ считай дефектом; "
            "у безруких/безногих существ по канону или рефу (колобки, шары, countryballs) отсутствие рук и ног — НОРМА (включая случаи, когда общий приз/предмет стоит на столе между их прижатыми круглыми боками — НЕ требуй дорисовывать им руки, если предмет устойчиво стоит между ними!), КРОМЕ случая, когда заказ прямо просит превратить их в людей/аниме-героев или прямо требует ручного инструмента/жеста ладонями (мазать ножом, жест six-seven — тогда у них должны быть аккуратные стилизованные мультяшные кисти/перчатки, а НЕ плоские ласты снизу шара и НЕ разноцветные обрубки-заплатки); "
            "у животных вроде котов/собак — ровно 4 лапы с естественными суставами и 1 хвост: пропавшая передняя/задняя лапа (3-лапый кот/пёс!), лишняя нога, слитые лапы или двойной хвост = СТРОГО defect + severity=\"critical\"); "
            "(б) непрерывный 3D-скелет, стопы и пропорции длины через перекрытия (если рука/нога уходит за чужое тело/броню/плащ и выходит в другом месте — мысленно соедини плечо/бедро → сустав → видимый конец: "
            "может ли реальная кость дойти туда под этим углом и длиной БЕЗ прохода сквозь чужой торс, выворота сустава и «резинового» растяжения? "
            "Стопа/голень/бедро/рука, вынырнувшая с противоположной стороны чужого тела/плеча или из-под чужого плаща, пустая видимая штанина без стопы/обуви там где она открыто висит в воздухе, а также «резиновая» нога/рука, явно растянутая ~1.5× длиннее парной конечности/торса = СТРОГО defect + severity=\"critical\"! "
            "ЕСТЕСТВЕННАЯ ОККЛЮЗИЯ — НОРМА (НИКОГДА не дефект!): кисти, руки, ступни или ноги, естественно скрытые за мебелью, ступенями, штаниной/одеждой, предметами переднего плана, другими персонажами или краем кадра, считаются `consistent` — НЕ требуй рисовать скрытые ступни! Также НЕ бракуй естественно подвёрнутый большой палец или частично скрытые пальцы при боковом хвате края/предмета, если силуэт кисти естественный); "
            "(в) точку выхода, кинематику 4 рук в парных объятиях и хиральность (проследи КАЖДУЮ руку по цепочке своё плечо -> локоть -> запястье -> кисть: две руки одного героя на одном плече партнёра или рука, выныривающая из-за дальнего края чужой спины без пути от своего плеча = `critical`; большой палец видимой кисти соответствует левой/правой руке и стороне ладони/тыла — правая ладонь на левой руке или две одинаковые кисти = СТРОГО defect + severity=\"critical\"; фантомная голая кисть вместо перчатки = СТРОГО `critical`); "
            "(г) лица и глаза (пустые/выбеленные глаза без зрачков там где стиль предполагает зрачки, сильное непроизвольное косоглазие, «поплывшее» лицо, двойной рот, лишние зубы, очки/брови висящие мимо лица, сломанные уши/рога = СТРОГО defect + severity=\"critical\"); "
            "(д) масштаб, физическую посадку, регулярные сетки и логику в фокусе (1 — масштаб голова:торс:ноги соответствует возрасту и рефу: сжатие подростка/взрослого в чиби-карлика ~2.5–3 головы, персонаж переднего плана на ≥30% меньше заднего или два одинаковых предмета рядом вроде геймпадов с разницей масштаба ~2× = `critical`; 2 — посадка на мебель: таз и бёдра сидящего лежат НА плоскости сиденья, а не «растут по грудь» из плоской подушки дивана = `critical`; 3 — регулярные сетки: на шахматной доске буквально сосчитай ряды × столбцы и проверь разный цвет крайних углов одной стороны — `!= 8×8` = `critical`; 4 — физический/оптический абсурд в центре действия: трубочка для питья в тарелке с едой, луч проектора мимо работающего экрана, предметы сквозь пальцы, парящие герои, артефактные пятна/логотипы = СТРОГО ok=false, severity=\"critical\", а не мелкое замечание!). "
            "Пометку `uncertain` в `anatomy_observations` используй ТОЛЬКО для реально мелких/скрытых пальцев — любая телепортация/разрыв ноги или руки, «резиновая» вытянутая конечность, 6+ или недосчёт 2–4 пальцев на видной кисти человека, фантомная голая кисть вместо перчатки, 3-лапый кот/зверь, зеркальная кисть, третья рука, "
            "лишнее колено-петля, рука из спины, поломанное лицо/глаза, пустая штанина без ноги, прохождение предмета сквозь кисть, слипшиеся персонажи, битый текст = СТРОГО `defect` и `severity=\"critical\"`!\n"
            "2) полнота: если в запросе перечислены эпизоды, кадры, герои или реплики, пройди по КАЖДОМУ и найди его на картинке; "
            "ненайденные назови в problems и defects поимённо. Пропала заметная часть заказа или проигнорирована ключевая трансформация из запроса (например, превратить шары/колобков в сёнэн-аниме героев в боевых стойках с цветными аурами, или превратить героя в сосиску) — СТРОГО ok=false и severity=\"critical\", даже если картинка красивая; "
            "для сцены с несколькими героями сопоставь каждого с его отдельным источником и проверь, что двое не превратились в группу или наоборот;\n"
            "если промпт генератора разошёлся со словами человека (стиль, персонаж, настроение, состав людей), правы слова человека; "
            "верность заказу оценивай в первую очередь по `Что хотел человек`, потом по `Заказ Славика художнику`, НЕ ставь ok=false / severity=\"critical\" из-за второстепенных режиссёрских выдумок промпта, которых не просил человек (например, рука на поясе вместо груди, оттенок текстуры шляпы, простые чёрные зрачки в мелком кадре комикса). При явном запросе альтернативного облика (другой пол/возраст/обычная одежда/животное) НЕ требуй матросский или человеческий `self_look`;\n"
            "3) референсы, знаковые аксессуары и живая мимика: персонаж, предмет или кадр с рефа не узнаётся, забыт, взят не тот или его оригинальные черты, пропорции и биологический вид заметно искажены (самовольно сжат в чиби/карикатуру или обычному коту пририсовали рысьи кисточки без просьбы человека); "
            "пропал знаковый мелкий аксессуар с рефа (штанга микрофона с насадкой на наушниках превратилась в висящее пятно, пропала маска `<!>`, брошь, перепутана сторона рычага в соседних кадрах) или при замене логотипа/эмблемы остался висеть кусок старого знака (например, старая корона над новым бантом) = СТРОГО `ok: false`, `severity: \"critical\"`; "
            "при добавлении героя шляпа/реквизит соседа перекрыла его ключевую деталь (например, съела одно из двух кошачьих ушек) или подвесная игрушка срослась с подставкой ёлки; "
            "ЗАМОРОЗКА МИМИКИ РЕФА В КОМИКСАХ И СЮЖЕТЕ: если персонаж механически сохранил застывшую маниакальную ухмылку/высунутый язык/гримасу с рефа в кадрах, где по сюжету и реплике требуется скепсис, неловкая пауза, грусть или спокойное действие — СТРОГО `ok: false`, `severity: \"critical\"`; при правке изменено то, что менять не просили;\n"
            "4) текст и комиксы (ДОСЛОВНАЯ ВЫЧИТКА!): если на картинке есть ЛЮБЫЕ надписи, облачка диалогов, звуки (SFX) или таблички — "
            "Сверь по панелям порядок чтения, говорящего и смысл относительно оригинала. В problems и defects.where укажи номер панели и расхождение. "
            "Для реального устройства проследи соединения от начала до конца по референсу. "
            "СНАЧАЛА дословно и побуквенно перепиши КАЖДУЮ видимую надпись/облако в поле `transcribed_text` (как реально нарисовано на картинке, "
            "НЕ додумывая правильное слово!). Затем сверь каждую букву: битая кириллица, бессмысленный набор букв, пропуск/подмена слова, "
            "оставшийся старый иностранный текст вместо перевода, пустой пузырь или перепутанные реплики — СТРОГО `ok: false`, `severity: \"critical\"`. "
            "Мелкая неразборчивая вывеска на дальнем плане, которую никто не просил и не читает, — `minor`.\n"
            + people_sys_rule
            + (
                "Для 18+ сцен (allow_nsfw=1) формулируй `repair_hint` и `defects[].how_to_fix` ТОЛЬКО безопасным спортивно-комедийным языком "
                "(`stockinged knees/calves clamping both sides of his helmet`, `playfully tilting beer mug`) и НИКОГДА не пиши триггеры "
                "вроде `thighs press`, `force to drink`, `choke`.\n"
                if allow_nsfw
                else ""
            )
            + "Мелкие стилистические расхождения проблемой не считай, но стиль, который человек прямо назвал, — требование. "
            "Различай тяжесть найденных проблем:\n"
            "- `severity: \"critical\"` — сломанная анатомия (лишние/сросшиеся/искажённые руки, ноги и пальцы, недосчёт 2–4 пальцев на видной/держащей кисти, "
            "телепортированная, проходящая сквозь чужое тело или «резиново» вытянутая конечность, пустая штанина без стопы, неверное число лап у животного, "
            "рука из-за спины/противоположного плеча, зеркальная кисть / две правые руки, лишнее колено-петля, поплывшее лицо/глаза/два рта, предметы сквозь пальцы), "
            "чужой, пропущенный или случайно склонированный соседний персонаж, битый/нечитаемый текст или опечатка в облаке, крупные артефактные пятна/логотипы/стрелки, или при правке изменение НЕ применено.\n"
            "- `severity: \"minor\"` — мелкий сдвиг второстепенного фона/мебели при композите персонажа на фото или крошечная второстепенная деталь костюма, не портящая узнаваемость и сцену.\n"
            "Ответь СТРОГО JSON: "
            '{"order_check": [{"want": "что просили", "seen": "что реально видно", "ok": true/false, "severity": "critical|minor"}], '
            '"observed_panels": [{"panel_id": "p1", "box": [0.0, 0.0, 0.5, 0.5], "status": "clean|defect|uncertain", "note": "что видно в панели (для комиксов/сеток)"}], '
            '"cast_audit": {"expected_count": 0, "observed_count": 0, "missing": [], "duplicates": [], "uncertain": []}, '
            '"inspect_regions": [] /* Для простых портретов 1–2 героев и локальных правок с уже приложенным кропом ДО/ПОСЛЕ оставляй ПУСТЫМ [], если всё чётко видно. Для многофигурных сцен (4+ людей/персонажей, улица, толпа) и комиксов ОБЯЗАТЕЛЬНО укажи 2–4 объекта {"label":"почему нужен зум","box":[0.0,0.0,0.5,0.5]} на переднеплановые кисти/ноги/таз людей, мелкие аксессуары с рефа (микрофон, маска, эмблема) и спорные зоны! */, '
            '"visible_text_count": число видимых надписей, "transcribed_text": ["дословный текст каждого видимого облака/надписи (или [] если текста нет)"], '
            '"neighbor_preserved": true/false, '
            '"anatomy_observations": [{"region": "персонаж/рука/глаза/лапы/перекрытие", "visible": "что реально видно", "assessment": "consistent|defect|uncertain"}], '
            '"defects": [{"where": "точное место (сектор + персонаж/часть тела/зона кадра)", "what": "что именно сломано", "how_to_fix": "precise positive English visual description of how that exact spot looks cleanly (avoid chat words like fix/redraw/replace)", "severity": "critical|minor"}], '
            '"ok": true/false, "severity": "none|minor|critical", "problems": ["[где] что именно не так"], "missing_people": ["кого забыли, если есть"], '
            '"unverified_resemblance": ["чьё сходство нельзя установить"], '
            '"repair_hint": "precise actionable English visual description of every target region when cleanly rendered while keeping everything else intact"}'
        )
        task = (
            sticker_alpha_note
            + diff_fact_note
            + ("Режим: ПРАВКА исходной картинки (РЕФЕРЕНС 1).\n" if edit_mode else "")
            + (f"ОЖИДАЕМЫЕ УЧАСТНИКИ НА КАРТИНКЕ ({len(exp_p)} чел.): {', '.join(exp_p)}.\n" if exp_p else "")
            + (
                f"В плане арт-директора перечислено записей cast: {expected_cast_count} "
                "(для массовых сцен с «не меньше N» или «и другие гости» дополнительные фоновые статисты не дефект; "
                "критичны пропущенные названные герои или явные клоны одного и того же персонажа).\n"
                if expected_cast_count >= 2 else ""
            )
            + (
                f"Что хотел человек (его слова и разговор перед заказом; это главное):\n{str(order_context).strip()}\n"
                if str(order_context or "").strip() else ""
            )
            + (f"Суть заказа: {str(intent).strip()[:300]}\n" if str(intent or "").strip() else "")
            + (f"Заказ Славика художнику (слова человека вместе с тем, что он добавил от себя): {raw_request}\n" if raw_request else "")
            + (f"Указания по референсам (что брать/игнорировать): {ref_notes_q}\n" if ref_notes_q else "")
            + f"Промпт генератора: {prompt}\n"
            + ("Список требований:\n" + "\n".join(f"- {c}" for c in checks) + "\n" if checks else "")
        )
        res_max_side, res_quality = (1280, 86) if extra_views else (1536, 88)
        content: list[dict[str, Any]] = [
            {"type": "text", "text": task},
            {"type": "text", "text": "РЕЗУЛЬТАТ:"},
            await asyncio.to_thread(_facade._vision_part, img_bytes, mime, res_max_side, res_quality),
        ]
        # Geometry alone decides whether the result needs magnified detail (already computed above so task header matches!).
        for z_lbl, z_raw, z_mime in extra_views:
            content.append({"type": "text", "text": z_lbl})
            content.append(await asyncio.to_thread(_facade._vision_part, z_raw, z_mime, 1024, 86))
        for i, (raw_r, mime_r) in enumerate(refs):
            lbl = labels[i] if i < len(labels) else f"Reference image #{i + 1}"
            slot = ref_slots[i] if (ref_slots and i < len(ref_slots)) else i + 1
            content.append({"type": "text", "text": f"РЕФЕРЕНС {slot}: {lbl}"})
            content.append(await asyncio.to_thread(_facade._vision_part, raw_r, mime_r, 896, 84))
        qa_models = build_vision_fallback_chain(
            vision_model,
            allow_nsfw=allow_nsfw,
            settings=self.settings,
            llm=self.llm,
        ) or [vision_model]
        qa_effort = "low" if (is_sticker and not refs and not edit_mode) else "medium"
        qa_max_toks = 4500 if qa_effort == "medium" else 2400
        res = None
        last_qa_err: Optional[Exception] = None
        for idx_qm, qa_mdl in enumerate(qa_models):
            try:
                qa_timeout = 65.0 if idx_qm < len(qa_models) - 1 else 90.0
                res = await self.llm.chat_complete(
                    [{"role": "system", "content": qa_sys_msg}, {"role": "user", "content": content}],
                    model=qa_mdl,
                    temperature=0.1,
                    reasoning_effort=qa_effort,
                    max_tokens=qa_max_toks,
                    session_key="vision_art_qa",
                    allow_fallback=(idx_qm == len(qa_models) - 1),
                    timeout=qa_timeout,
                )
                break
            except Exception as e_qa:
                if report_out is not None:
                    report_out.setdefault("failures", []).append({"model": qa_mdl, "error": type(e_qa).__name__})
                last_qa_err = e_qa
                log.warning("Visual QA candidate %s failed: %s", qa_mdl, e_qa)
        _missing_alpha_msg = (
            "У стикера отсутствует прозрачный фон (неоднородный непрозрачный задник). "
            "|| FIX: Isolate the character on a fully transparent alpha background with no solid backdrop or scenery."
        )
        if res is None:
            log.warning("Visual QA skipped: %s", last_qa_err)
            if sticker_missing_alpha:
                return False, _missing_alpha_msg
            return True, "qa_skipped"
        try:
            txt = str(res.get("content") or "")
            j = _extract_json_obj(txt)
            if report_out is not None:
                report_out.update(model=res.get("model") or qa_mdl, report=j if j is not None else txt,
                                  usage=res.get("usage"))
            if j is not None:
                # Never silently default a missing `ok` field in malformed JSON to True (treat as qa_skipped!)
                if "ok" not in j or j.get("ok") is None:
                    log.warning("Visual QA JSON missing explicit 'ok' field -> qa_skipped")
                    if sticker_missing_alpha:
                        return False, _missing_alpha_msg
                    return True, "qa_skipped"
                raw_ok = j.get("ok")
                if isinstance(raw_ok, bool):
                    ok = raw_ok
                elif isinstance(raw_ok, str):
                    low_ok = raw_ok.strip().lower()
                    if low_ok in ("true", "1", "yes", "да"):
                        ok = True
                    elif low_ok in ("false", "0", "no", "нет"):
                        ok = False
                    else:
                        if sticker_missing_alpha:
                            return False, _missing_alpha_msg
                        return True, "qa_skipped"
                else:
                    if sticker_missing_alpha:
                        return False, _missing_alpha_msg
                    return True, "qa_skipped"
                transcript = j.get("transcribed_text")
                anat_obs = list(j.get("anatomy_observations") or []) if isinstance(j.get("anatomy_observations"), list) else []
                raw_defects = list(j.get("defects") or []) if isinstance(j.get("defects"), list) else []
                order_rows = [r for r in (j.get("order_check") or []) if isinstance(r, dict)]
                observed_panels = [p for p in (j.get("observed_panels") or []) if isinstance(p, dict)]
                cast_audit = j.get("cast_audit") if isinstance(j.get("cast_audit"), dict) else {}

                # Hybrid Structural + Semantic Visual QA 2.1 (Phase B):
                # Skip redundant Phase B if Phase A ALREADY failed critically (except multi-panel localization),
                # and trigger full-res zoom on multi-panel comics, explicit inspect_regions, or uncertain anatomy.
                phase1_crit = (
                    (not ok)
                    or str(j.get("severity") or "").strip().lower() == "critical"
                    or any(
                        isinstance(d, dict) and str(d.get("severity") or "critical").strip().lower() != "minor"
                        for d in raw_defects
                    )
                    or any(
                        isinstance(a, dict) and str(a.get("assessment") or "").strip().lower() == "defect"
                        for a in anat_obs
                    )
                )
                phase2_targets: list[dict[str, Any]] = []
                if enable_phase2 and not is_sticker and (not phase1_crit or len(observed_panels) >= 2):
                    for ir in (j.get("inspect_regions") or []):
                        if isinstance(ir, dict) and normalize_box(ir.get("box")):
                            phase2_targets.append({"label": str(ir.get("label") or "inspect"), "box": ir["box"]})
                    if len(observed_panels) >= 2:
                        has_flagged_panel = any(
                            str(op.get("status") or "").strip().lower() in ("uncertain", "defect")
                            for op in observed_panels
                        )
                        zoom_all_panels = (not phase2_targets) and (not has_flagged_panel)
                        for op in observed_panels:
                            st_p = str(op.get("status") or "").strip().lower()
                            if normalize_box(op.get("box")) and (st_p in ("uncertain", "defect") or zoom_all_panels):
                                phase2_targets.append({
                                    "label": f"panel {op.get('panel_id') or len(phase2_targets) + 1}: {op.get('note') or st_p or 'panel check'}",
                                    "box": op["box"],
                                })
                    for ao in anat_obs:
                        if isinstance(ao, dict) and str(ao.get("assessment") or "").strip().lower() == "uncertain" and normalize_box(ao.get("box")):
                            phase2_targets.append({"label": str(ao.get("region") or "anatomy"), "box": ao["box"]})
                if phase2_targets:
                    zoom_regions = await asyncio.to_thread(crop_fullres_regions, img_bytes, phase2_targets, max_regions=4)
                    if zoom_regions:
                        p2_sys = (
                            "Ты — Visual QA Фаза B (углублённая проверка full-res кропов из исходного оригинала). "
                            "Перед тобой ТОЛЬКО увеличенные фрагменты проверяемого результата. Внимательно проверь на КАЖДОМ фрагменте: "
                            "1) ноги, колени, ступни, таз, посадку и кисти/пальцы/хиральность (ровно 5 пальцев на видных человеческих кистях/перчатках, без «утиных ласт» и разноцветных обрубков); "
                            "2) лица, глаза, знаковые аксессуары с рефа (микрофон на наушниках, маска, брошь, отсутствие кусков старого удалённого логотипа) и соответствие мимики сюжету кадра (нет ли застывшей неуместной ухмылки с рефа); "
                            "3) дословность и читаемость кириллицы/надписей; "
                            "4) лишние/оторванные части тела или клоны. "
                            "Ответь СТРОГО JSON: "
                            '{"anatomy_observations":[{"region":"...","visible":"...","assessment":"consistent|defect|uncertain"}],'
                            '"defects":[{"where":"...","what":"...","how_to_fix":"precise positive English visual description","severity":"critical|minor"}],'
                            '"cast_audit":{"missing":[],"duplicates":[]},'
                            '"notes":[]}'
                        )
                        p2_content: list[dict[str, Any]] = [
                            {"type": "text", "text": f"Исходный заказ: {raw_request[:800]}\nПроверь увеличенные зоны:"},
                        ]
                        for z_lbl, z_bytes, z_mime in zoom_regions:
                            p2_content.append({"type": "text", "text": z_lbl})
                            p2_content.append(await asyncio.to_thread(_facade._vision_part, z_bytes, z_mime, 896, 90))
                        try:
                            p2_res = await self.llm.chat_complete(
                                [{"role": "system", "content": p2_sys}, {"role": "user", "content": p2_content}],
                                model=qa_mdl,
                                temperature=0.1,
                                reasoning_effort="low",
                                max_tokens=1800,
                                session_key="vision_art_qa_phase2",
                                allow_fallback=True,
                                timeout=45.0,
                            )
                            p2_j = _extract_json_obj(str((p2_res or {}).get("content") or ""))
                            if isinstance(p2_j, dict):
                                if report_out is not None:
                                    report_out["phase2"] = {"regions": [r[0] for r in zoom_regions], "report": p2_j}
                                if isinstance(p2_j.get("anatomy_observations"), list):
                                    anat_obs.extend(x for x in p2_j["anatomy_observations"] if isinstance(x, dict))
                                if isinstance(p2_j.get("defects"), list):
                                    raw_defects.extend(x for x in p2_j["defects"] if isinstance(x, dict))
                                p2_ca = p2_j.get("cast_audit")
                                if isinstance(p2_ca, dict):
                                    for ck in ("missing", "duplicates"):
                                        if isinstance(p2_ca.get(ck), list) and p2_ca[ck]:
                                            cast_audit[ck] = list(dict.fromkeys([*(cast_audit.get(ck) or []), *p2_ca[ck]]))
                        except Exception as p2_err:
                            log.warning("Visual QA Phase B zoom pass skipped: %s", p2_err)
                            if report_out is not None:
                                report_out["phase2_error"] = type(p2_err).__name__

                from . import flight
                flight.record("art.readback", {
                    "order_check": order_rows,
                    "observed_panels": observed_panels,
                    "cast_audit": cast_audit,
                    "transcribed_text": transcript, "visible_text_count": j.get("visible_text_count"),
                    "neighbor_preserved": j.get("neighbor_preserved"),
                    "anatomy_observations": anat_obs,
                    "defects": raw_defects,
                    "missing_people": j.get("missing_people"), "unverified_resemblance": j.get("unverified_resemblance"),
                }, artifact=flight.digest(img_bytes))
                complete = isinstance(transcript, list) and all(
                    isinstance(line, str) and line.strip() for line in transcript
                )
                if "visible_text_count" in j:
                    count = j["visible_text_count"]
                    complete = complete and type(count) is int and count == len(transcript)
                if edit_mode:
                    complete = complete and isinstance(j.get("neighbor_preserved"), bool)
                neighbor_changed = edit_mode and j.get("neighbor_preserved") is False
                if exp_p and any(not isinstance(j.get(k), list) for k in ("missing_people", "unverified_resemblance")):
                    complete = False
                anat_defects: list[str] = []
                if isinstance(anat_obs, list):
                    for obs in anat_obs:
                        if not isinstance(obs, dict):
                            continue
                        if str(obs.get("assessment") or "").strip().lower() == "defect":
                            reg = str(obs.get("region") or "анатомия").strip()
                            vis = str(obs.get("visible") or "").strip()
                            anat_defects.append(f"{reg}: {vis}" if vis else reg)
                located_crit_probs: list[str] = []
                located_crit_fixes: list[str] = []
                located_minor_probs: list[str] = []
                if isinstance(raw_defects, list):
                    for d_item in raw_defects:
                        if not isinstance(d_item, dict):
                            continue
                        d_where_tag = _format_defect_location(str(d_item.get("where") or ""))
                        d_what = re.sub(r"\s+", " ", str(d_item.get("what") or "")).strip()
                        d_fix = re.sub(r"\s+", " ", str(d_item.get("how_to_fix") or "")).strip()
                        d_sev = str(d_item.get("severity") or ("minor" if str(j.get("severity") or "").strip().lower() == "minor" else "critical")).strip().lower()
                        if not (d_what or d_fix):
                            continue
                        loc_txt = f"{d_where_tag} {d_what}".strip() if d_where_tag else d_what
                        if d_sev == "minor":
                            if loc_txt:
                                located_minor_probs.append(loc_txt)
                        else:
                            if loc_txt:
                                located_crit_probs.append(loc_txt)
                            if d_fix:
                                located_crit_fixes.append(f"{d_where_tag} {d_fix}" if d_where_tag else d_fix)
                # The checker's own words "asked for this, see that" count like its defects, even when its verdict forgets them.
                order_missed = [
                    re.sub(r"\s+", " ", f"просили: {r.get('want')}; на картинке: {r.get('seen')}").strip()
                    for r in order_rows if r.get("ok") is False and str(r.get("severity") or "critical").strip().lower() != "minor"
                ]
                if neighbor_changed or j.get("severity") == "critical" or anat_defects or located_crit_probs or order_missed:
                    ok = False
                sev = str(j.get("severity") or ("none" if ok else "critical")).strip().lower()
                if anat_defects or located_crit_probs or order_missed:
                    sev = "critical"
                raw_problems = [str(x).strip() for x in (j.get("problems") or []) if str(x).strip()]
                problems: list[str] = []
                for lp in located_crit_probs + located_minor_probs:
                    if lp and not any(lp[:32].lower() in p.lower() for p in problems):
                        problems.append(lp)
                for rp in raw_problems:
                    if not any(rp[:28].lower() in p.lower() or p[:28].lower() in rp.lower() for p in problems):
                        problems.append(rp)
                for ad in anat_defects:
                    if not any(ad[:28].lower() in p.lower() for p in problems):
                        problems.append(ad)
                if order_missed and not located_crit_probs:
                    problems[:0] = order_missed
                if complete and readback is not None:
                    readback[:] = transcript
                missing_p = [str(x).strip() for x in (j.get("missing_people") or []) if str(x).strip()]
                for ca_m in (cast_audit.get("missing") or []):
                    s_m = str(ca_m).strip()
                    if s_m and s_m not in missing_p:
                        missing_p.append(s_m)
                dup_p = [str(x).strip() for x in (cast_audit.get("duplicates") or []) if str(x).strip()]
                if dup_p:
                    ok = False
                    sev = "critical"
                    problems.append("непредусмотренные дубликаты персонажей: " + ", ".join(dup_p))
                if not exp_p and not refs and not unv_p:
                    unv_res = []
                else:
                    unv_res = [str(x).strip() for x in (j.get("unverified_resemblance") or []) if str(x).strip()]
                    for up in unv_p:
                        if up not in unv_res:
                            unv_res.append(up)
                if neighbor_changed and not problems:
                    problems.append("При правке изменился соседний персонаж или объект.")
                if missing_p:
                    ok = False
                    sev = "critical"
                    problems.append("пропущены участники: " + ", ".join(missing_p))
                # v13.1: Do NOT trigger a 2x-latency/2x-cost regeneration for minor background/composite nitpicks
                # on fresh generations when all requested characters & anatomy are clean!
                if (not ok) and sev == "minor" and (not edit_mode) and (not missing_p):
                    ok = True
                unv_note = (f"сходство не подтверждено для: {', '.join(unv_res)}" if unv_res else "")
                fix = str(j.get("repair_hint") or j.get("reason") or "").strip()
                if located_crit_fixes:
                    loc_fix_joined = "; ".join(f"{i}) {lf}" for i, lf in enumerate(located_crit_fixes[:6], 1))
                    if fix and fix[:32].lower() not in loc_fix_joined.lower():
                        fix = f"{loc_fix_joined}. {fix}"
                    else:
                        fix = loc_fix_joined
                if missing_p and "missing" not in fix.lower():
                    fix = (fix + "; " if fix else "") + f"Include every missing person clearly: {', '.join(missing_p)}"
                if dup_p and "duplicate" not in fix.lower():
                    fix = (fix + "; " if fix else "") + f"Keep only one instance of each duplicated character and replace the unintended duplicate cleanly: {', '.join(dup_p)}"
                if sticker_missing_alpha:
                    ok = False
                    sev = "critical"
                    if not any("прозрач" in p.lower() or "transparen" in p.lower() or "альфа" in p.lower() for p in problems):
                        problems.append("У стикера отсутствует прозрачный фон (неоднородный непрозрачный задник).")
                    if "transparent" not in fix.lower():
                        fix = (fix + "; " if fix else "") + "Isolate the character on a fully transparent alpha background with no solid backdrop or scenery."
                if j.get("severity") == "critical" and not problems:
                    problems.append("Проверка отметила критическое расхождение.")
                if ok and not complete:
                    # A partial response cannot confirm a pass. Keep explicit negative evidence.
                    if problems:
                        return False, "; ".join(filter(None, [*problems, unv_note]))[:900]
                    if sticker_missing_alpha:
                        return False, _missing_alpha_msg
                    return True, "qa_skipped"
                if ok and not problems and not unv_note:
                    return True, ""
                if ok:
                    notes = list(problems)
                    if unv_note:
                        notes.append(unv_note)
                    return True, "; ".join(notes)[:600]
                if unv_note:
                    problems.append(unv_note)
                findings = "; ".join(problems)[:900] or "Проверка отметила несоответствие без пояснения."
                return False, (f"{findings} || FIX: {fix}" if findings and fix else (findings or fix))[:1400]
        except Exception as e:
            log.warning("Visual QA skipped: %s", e)
        if sticker_missing_alpha:
            return False, _missing_alpha_msg
        return True, "qa_skipped"
