"""ArtPipeline layer: ArtQa."""
from __future__ import annotations

from .art_base import (
    Any,
    Optional,
    _build_qa_zoom_crops,
    _extract_json_obj,
    _format_defect_location,
    _inspect_sticker_alpha_sync,
    asyncio,
    build_vision_fallback_chain,
    log,
    prepare_small_ref_for_vision,
    re,
)
from .art_core import ArtCore
from .art_diff import describe_zones, measure_edit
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
        enable_phase2: bool = False,
        intent_change: str = "",
        repair_targets: Optional[list[dict[str, Any]]] = None,
    ) -> tuple[bool, str]:
        """One look at the finished picture against the order: order_check, cast audit, defects. An edit also comes with its real change
        zones and their before/after. The full-res second look (`enable_phase2`) is off: in 10 recorded calls it found no defect of its own.
        Returns (ok, findings). Transport failures return (True, 'qa_skipped') -> caller marks status='unverified'."""
        from . import art_pipeline as _facade

        if readback is not None:
            readback.clear()
        checks = [str(c).strip() for c in (checklist or []) if str(c).strip()]
        refs = list(ref_images or [])
        labels = list(ref_labels or [])
        diff_dict: Optional[dict[str, Any]] = dict(diff_metrics) if isinstance(diff_metrics, dict) else None
        before_after: list[tuple[str, bytes, str]] = []
        # Only a byte-for-byte identical result is settled without the model. A moustache or one letter always goes to it, with the facts.
        if edit_mode and refs and refs[0][0]:
            if diff_dict is None:
                diff_dict = await asyncio.to_thread(
                    measure_edit, img_bytes, refs[0][0], target_box=edit_box, mask_bytes=mask_bytes
                )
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
            spots = [("целевая зона правки", normalize_box(edit_box))]
            spots += [(f"зона {z['id']}", z["box"]) for z in (diff_dict.get("zones") or {}).get("zones", ())]
            for spot_label, box in spots:
                if box and (box[2] - box[0]) * (box[3] - box[1]) <= 0.50:
                    pair = await asyncio.to_thread(build_before_after_roi_crop, img_bytes, refs[0][0], box, label=spot_label)
                    if pair is not None:
                        before_after.append(pair)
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
        extra_views: list[tuple[str, bytes, str]] = [*zoom_crops, *before_after]
        diff_fact_note = ""
        if edit_mode and diff_dict:
            if zones_said := describe_zones(diff_dict.get("zones")):
                diff_fact_note = f"Сравнение с исходником (измерение, не вердикт): {zones_said}\n"
            if diff_dict.get("mask_rejected_by_provider"):
                diff_fact_note += "Маску правки сервис не принял, художник перерисовывал весь кадр.\n"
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
            + "Не считай дефектом естественное отличие пропорций `2:3` vs `9:16` или `3:2` vs `16:9`, если пользователь сам явно не требовал точное соотношение сторон. "
            + "Сверь результат с запросом, со списком требований и с каждым референсом. "
            "Если найдёшь реальный артефакт или дефект — ОБЯЗАТЕЛЬНО опиши в `defects` ТОЧНО, ЧТО И ГДЕ ИМЕННО сломано (сектор/часть кадра + конкретный персонаж/предмет/часть тела), чтобы ремонтник мог точечно исправить это место!\n"
            + (
                "Это ПРАВКА исходной картинки (РЕФЕРЕНС 1): сравни РЕЗУЛЬТАТ с РЕФЕРЕНС 1 глазами — проверь, что запрошенное изменение "
                "РЕАЛЬНО и наглядно применено, нет новых артефактов, а сохраняемое совпадает с Image 1 по месту, цвету, числу и форме "
                "(если слова промпта расходятся с Image 1 — прав Image 1!). "
                "СОХРАННОСТЬ СОСЕДЕЙ: сравни КАЖДОГО НЕЗАТРОНУТОГО персонажа (лицо, причёску, аксессуары, руки, позу) между РЕЗУЛЬТАТ и РЕФЕРЕНС 1 — если сосед стал клоном, потерял часть тела/предмет или поплыл — `ok=false`, `critical`! "
                "(Естественная дорисованная деталь стола/фона непосредственно на месте удалённого объекта, которая раньше была скрыта за ним, — НОРМА или `minor`, не `critical`.)\n"
                if edit_mode
                else ""
            )
            + "СНАЧАЛА СМЫСЛ, ПОТОМ ТЕХНИКА. До любых пальцев заполни `order_check` (3–8 строк, от главного к мелочам): "
            "главное желание и шутка (читаются ли с одного взгляда), кто есть кто, ключевое действие и жест, размер и пустота, названный стиль и цвет (в споре промпта с заказом правы слова человека; стиль, который человек прямо назвал, — требование). "
            "Число героев — требование, только если его назвал сам человек («не меньше N» выполнено при N и больше; число из промпта — замысел режиссёра, расхождение с ним `minor`). "
            "Если предмет просили целиком — назови его крайние точки и проверь, есть ли фон между ними и краем кадра. "
            "`want` — что просил человек; `seen` — что реально видно на картинке. Прямой промах по желанию человека — `critical`; повтори в `defects` с `how_to_fix`. "
            "Невышедшая режиссёрская находка, о которой человек не просил, — `minor`. Чужая техника вместо заказанной — `critical`.\n"
            "Потом пошагово проверь КАЖДУЮ зону (НЕ останавливайся на первом дефекте — пройди по ВСЕМ героям, панелям, кистям, лапам животных, лицам, закреплённым деталям рефа и надписям):\n"
            "1) анатомия, лица, животные и физика (Физическая 3D-анатомия ВСЕГДА главнее промпта генератора — проход сквозь торс/броню или телепортация конечности = `critical`!):\n"
            "(а) счёт конечностей и пальцев: ровно 2 руки от плеч до кистей и ровно 2 ноги от бёдер до стоп (нет третьей руки, лишнего колена-петли); "
            "на крупных раскрытых/поднятых/держащих кистях — ровно 5 пальцев, НЕ 6+ и НЕ недосчёт 2–4 пальцев (не бракуй ракурсные 3/4 кисти в перспективе, естественно расслабленные/покоящиеся кисти с мягко подвёрнутыми пальцами и ладонь ребром); "
            "у стилизованных мультяшных маскотов-нелюдей допустимы 4 пальца; необычное число из заказа соблюдай; "
            "у безруких/безногих существ по канону или рефу (колобки, шары) отсутствие рук и ног — НОРМА, КРОМЕ случая, когда заказ прямо просит превратить их в людей/аниме-героев; если заказ требует от них ручного действия или жеста ладонями, белые мультяшные перчатки рядом с шаром (в т.ч. парящие) — тоже НОРМА, а не оторванная кисть; "
            "у животных — ровно 4 лапы и 1 хвост (3-лапый зверь, лишняя нога, двойной хвост = `critical`);\n"
            "(б) непрерывный 3D-скелет через перекрытия: стопа/голень/рука с противоположной стороны чужого тела, пустая висящая штанина, «резиновая» нога/рука ~1.5× длиннее парной = `critical`; естественная окклюзия за мебелью/одеждой/краем кадра — НОРМА (`consistent`);\n"
            "(в) точка выхода и хиральность (проверь, что большой палец видимой кисти соответствует левой/правой руке): две руки одного героя на одном плече партнёра, рука из чужой спины, зеркальная кисть / две правые руки, голая кисть вместо перчатки = `critical`;\n"
            "(г) лица и глаза: выбеленные глаза без зрачков, поплывшее лицо, двойной рот, лишние зубы, очки мимо лица = `critical`;\n"
            "(д) масштаб, посадка и логика: сжатие взрослого в чиби-карлика ~2.5–3 головы, посадка «по грудь» в диван, кривая регулярная сетка (`!= 8×8`), трубочка в тарелке, предметы сквозь пальцы, парящие герои, артефактные пятна/логотипы = `critical`. "
            "`uncertain` в `anatomy_observations` — только для реально мелких/скрытых пальцев; любой явный дефект из (а)-(д) = `defect`.\n"
            "2) полнота: пройди по каждому эпизоду, кадру, герою и реплике заказа; пропущенное или игнор ключевой трансформации = `critical`. Верность заказу оценивай прежде всего по `Что хотел человек`, не требуй `self_look` при заказе иного облика;\n"
            "3) референсы и закреплённые детали: герой/предмет с рефа не узнаётся или самовольно искажён (чиби/карикатура без просьбы); "
            "проверь всё, что на рефе закреплено на герое (у лица, на голове, в ухе, на одежде): на месте, пропало или висит отдельно — запиши в `ref_details` (`missing` или `detached` для заметной детали = `critical`);\n"
            "4) текст и комиксы (ДОСЛОВНАЯ ВЫЧИТКА!): в комиксе назови выражение каждого видимого героя в КАЖДОЙ панели и сравни с его репликой и действием (буквально застывшая одинаковая гримаса с рефа через все панели вопреки сюжету = `critical`, а живая авторская трактовка эмоции в пределах роли — `minor`); сверь порядок чтения и говорящего. "
            "Для всех видимых надписей СНАЧАЛА дословно перепиши каждую в `transcribed_text` (как реально нарисовано); битая кириллица, опечатка, пропуск слова, старый иностранный текст вместо перевода, пустой пузырь или перепутанные реплики = `critical`; мелкая нечитаемая фоновая вывеска = `minor`.\n"
            + people_sys_rule
            + (
                "Для 18+ сцен (allow_nsfw=1) формулируй `repair_hint` и `defects[].how_to_fix` ТОЛЬКО безопасным спортивно-комедийным языком "
                "(`stockinged knees/calves clamping both sides of his helmet`, `playfully tilting beer mug`), без триггеров `thighs press`, `force to drink`, `choke`.\n"
                if allow_nsfw
                else ""
            )
            + "Различай тяжесть: `critical` — сломанная анатомия/лицо/текст/смысл/пропущенный или клонированный герой/отвалившаяся деталь рефа/неприменённая правка/сломанный сосед; `minor` — мелкий сдвиг фона или дорисованной за удалённым объектом детали, крошечная деталь костюма или нюанс выражения лица, не ломающий смысл заказа.\n"
            "Ответь СТРОГО JSON: "
            '{"order_check": [{"want": "что просили", "seen": "что реально видно", "ok": true/false, "severity": "critical|minor"}], '
            + (
                '"observed_panels": [{"panel_id": "p1", "box": [0.0, 0.0, 0.5, 0.5], "status": "clean|defect|uncertain", "note": "что видно в панели"}], '
                '"inspect_regions": [{"label": "почему нужен зум", "box": [0.0, 0.0, 0.5, 0.5]}], '
                if enable_phase2 else ""
            )
            + '"cast_audit": {"observed_count": 0, "missing": [], "duplicates": [], "uncertain": []}, '
            '"ref_details": [{"ref": 1, "name": "герой", "detail": "закреплённая деталь с рефа", "seen": "in_place|missing|detached"}], '
            '"visible_text_count": число видимых надписей, "transcribed_text": ["дословный текст каждой надписи (или [])"], '
            '"neighbor_preserved": true/false, '
            '"anatomy_observations": [{"region": "персонаж/часть тела", "visible": "что реально видно", "assessment": "consistent|defect|uncertain"}], '
            '"defects": [{"where": "точное место", "what": "что именно сломано", "how_to_fix": "precise positive English visual description (avoid chat words like fix/redraw/replace)", "severity": "critical|minor"}], '
            '"ok": true/false, "severity": "none|minor|critical", "problems": ["[где] что не так"], "missing_people": ["кого забыли"], '
            '"unverified_resemblance": ["чьё сходство нельзя установить"], '
            '"repair_hint": "precise actionable English visual description of every target region while keeping everything else intact"}'
        )
        intent_change_note = (
            f"ПРИОРИТЕТНОЕ РЕШЕНИЕ СЛАВИКА (главнее старого плана и промпта): {str(intent_change).strip()}\n"
            if str(intent_change or "").strip()
            else ""
        )
        repair_eval_note = ""
        if repair_targets:
            rt_lines = [
                f"- {t.get('id') or f'f{idx}'} [{t.get('where') or '?'}]: {t.get('what') or ''}"
                for idx, t in enumerate(repair_targets, 1)
                if isinstance(t, dict)
            ]
            if rt_lines:
                repair_eval_note = (
                    "ЦЕЛЕВЫЕ НАХОДКИ РЕМОНТА (оцени каждую в JSON-поле `repair_eval`: "
                    '`[{"id":"f1","status":"fixed|remains|worse","note":"..."}]` и отдельно запиши новые ухудшения относительно Image 1 в `"regressions": ["..."]`):\n'
                    + "\n".join(rt_lines)
                    + "\n"
                )
        task = (
            intent_change_note
            + repair_eval_note
            + sticker_alpha_note
            + diff_fact_note
            + ("Режим: ПРАВКА исходной картинки (РЕФЕРЕНС 1).\n" if edit_mode else "")
            + (f"ОЖИДАЕМЫЕ УЧАСТНИКИ НА КАРТИНКЕ ({len(exp_p)} чел.): {', '.join(exp_p)}.\n" if exp_p else "")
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
        res_max_side, res_quality = (1280, 86) if zoom_crops else (1536, 88)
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
            up_r, up_mime, up_note = await asyncio.to_thread(prepare_small_ref_for_vision, raw_r, mime_r)
            content.append({"type": "text", "text": f"РЕФЕРЕНС {slot}: {lbl}{up_note}"})
            content.append(await asyncio.to_thread(_facade._vision_part, up_r, up_mime, 896, 84))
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
                # The checker itself rates what it found in `defects`. On 198 recorded answers the code raised its minor notes to critical three
                # times, and two of the three repairs made the picture worse. An anatomy note counts only when `defects` is empty.
                anat_defects: list[str] = []
                if isinstance(anat_obs, list) and not raw_defects:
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
                ref_details = [r for r in (j.get("ref_details") or []) if isinstance(r, dict)]
                ref_detail_issues: list[str] = []
                ref_detail_crit: list[str] = []
                for rd in ref_details:
                    seen_st = str(rd.get("seen") or "").strip().lower()
                    if seen_st in ("missing", "detached"):
                        r_name = str(rd.get("name") or f"реф #{rd.get('ref') or '?'}").strip()
                        r_det = str(rd.get("detail") or "деталь с рефа").strip()
                        st_ru = "пропала" if seen_st == "missing" else "висит отдельно"
                        msg_rd = f"[{r_name}] закреплённая деталь с рефа ({r_det}) {st_ru}"
                        ref_detail_issues.append(msg_rd)
                        rd_sev = str(rd.get("severity") or "").strip().lower()
                        rated_minor = rd_sev == "minor" or any(r_det[:18].lower() in m.lower() for m in located_minor_probs)
                        if not rated_minor:
                            ref_detail_crit.append(msg_rd)
                # The checker's own words "asked for this, see that" count like its defects, even when its verdict forgets them.
                order_missed = [
                    re.sub(r"\s+", " ", f"просили: {r.get('want')}; на картинке: {r.get('seen')}").strip()
                    for r in order_rows if r.get("ok") is False and str(r.get("severity") or "critical").strip().lower() != "minor"
                ]
                if neighbor_changed or j.get("severity") == "critical" or anat_defects or located_crit_probs or order_missed or ref_detail_crit:
                    ok = False
                sev = str(j.get("severity") or ("none" if ok else "critical")).strip().lower()
                if anat_defects or located_crit_probs or order_missed or ref_detail_crit:
                    sev = "critical"
                raw_problems = [str(x).strip() for x in (j.get("problems") or []) if str(x).strip()]
                problems: list[str] = []
                for lp in located_crit_probs + located_minor_probs + ref_detail_issues:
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
                # Build structured numbered findings (f1..fN) for Slavik without altering the (ok, hint) return signature.
                structured_findings: list[dict[str, Any]] = []
                def _add_finding(source: str, where: str, what: str, how_to_fix: str, severity: str, box: Any = None) -> None:
                    w_clean = re.sub(r"\s+", " ", str(what or "")).strip()
                    if not w_clean:
                        return
                    if any(w_clean[:32].lower() in str(ex.get("what") or "").lower() for ex in structured_findings):
                        return
                    structured_findings.append({
                        "id": f"f{len(structured_findings) + 1}",
                        "source": source,
                        "where": re.sub(r"\s+", " ", str(where or "")).strip(),
                        "what": w_clean,
                        "how_to_fix": re.sub(r"\s+", " ", str(how_to_fix or "")).strip(),
                        "severity": "minor" if str(severity or "").strip().lower() == "minor" else "critical",
                        "box": list(nb) if (nb := normalize_box(box)) else None,
                    })

                if isinstance(raw_defects, list):
                    for d_item in raw_defects:
                        if not isinstance(d_item, dict):
                            continue
                        d_sev = str(d_item.get("severity") or ("minor" if str(j.get("severity") or "").strip().lower() == "minor" else "critical")).strip().lower()
                        _add_finding(
                            "defect",
                            str(d_item.get("where") or ""),
                            str(d_item.get("what") or ""),
                            str(d_item.get("how_to_fix") or ""),
                            d_sev,
                            d_item.get("box"),
                        )
                for r in order_rows:
                    if r.get("ok") is False:
                        r_sev = str(r.get("severity") or "critical").strip().lower()
                        _add_finding(
                            "order",
                            "заказ",
                            f"просили: {r.get('want')}; на картинке: {r.get('seen')}",
                            "",
                            r_sev,
                        )
                for rd in ref_details:
                    seen_st = str(rd.get("seen") or "").strip().lower()
                    if seen_st in ("missing", "detached"):
                        r_name = str(rd.get("name") or f"реф #{rd.get('ref') or '?'}").strip()
                        r_det = str(rd.get("detail") or "деталь с рефа").strip()
                        st_ru = "пропала" if seen_st == "missing" else "висит отдельно"
                        rd_sev = "minor" if (str(rd.get("severity") or "").strip().lower() == "minor" or any(r_det[:18].lower() in m.lower() for m in located_minor_probs)) else "critical"
                        _add_finding(
                            "ref_detail",
                            r_name,
                            f"закреплённая деталь с рефа ({r_det}) {st_ru}",
                            f"Restore {r_det} properly attached on {r_name} matching the reference image",
                            rd_sev,
                        )
                for mp in missing_p:
                    _add_finding("cast", "состав", f"пропущен участник: {mp}", f"Include {mp} clearly matching reference", "critical")
                for dp in dup_p:
                    _add_finding("cast", "состав", f"непредусмотренный дубликат: {dp}", f"Keep only one instance of {dp}", "critical")
                for ad in anat_defects:
                    _add_finding("defect", "анатомия", ad, "", "critical")
                if sticker_missing_alpha:
                    _add_finding("alpha", "фон стикера", "отсутствует прозрачный фон", "Isolate character on fully transparent alpha background", "critical")
                if report_out is not None:
                    report_out["findings"] = structured_findings
                    if isinstance(j.get("repair_eval"), list):
                        report_out["repair_eval"] = [x for x in j["repair_eval"] if isinstance(x, dict)]
                    if isinstance(j.get("regressions"), list):
                        report_out["regressions"] = [str(x).strip() for x in j["regressions"] if str(x).strip()]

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
