"""ArtPipeline layer: ArtDirector."""
from __future__ import annotations

from .art_base import (
    Any,
    Optional,
    _extract_json_obj,
    _scene_with_cast,
    asyncio,
    build_vision_fallback_chain,
    log,
    re,
    resolve_art_director_model,
)
from .art_core import ArtCore


class ArtDirector(ArtCore):
    async def art_director_context(
        self,
        chat_id: int,
        *,
        allow_nsfw: bool,
        order_text: str,
        no_refs: bool = False,
        requester_id: int = 0,
        topic_id: Optional[int] = None,
        requester_preferences: Optional[dict[str, Any]] = None,
        requester_name: str = "",
    ) -> tuple[str, list[str], list[str]]:
        """Slavik's taste and look (canon cards), requester art preferences (0% regex), recent manners, and lessons."""
        canon_parts: list[str] = []
        if getattr(self.db, "conn", None) is not None:
            from .visual_identity import focus
            try:
                visual = await focus(self.db, chat_id, 0, order_text)
                if visual:
                    canon_parts.append(visual)
            except Exception as exc:
                log.debug("visual order context unavailable: %s", exc)
        # Pure AI + structured preferences (0% regex!):
        # - Skip default anime-girl `self_look` when `no_refs=True` OR when the requester's dossier has an
        #   explicit `preferences.slavik_look` (e.g., Spy prefers Slavik drawn as a guy).
        # - Otherwise pass `self_look` clearly labeled as Slavik's DEFAULT look so Prompt Master AI itself
        #   decides semantically whenever a prompt explicitly orders a different gender/species/form for Slavik.
        req_prefs = requester_preferences if isinstance(requester_preferences, dict) else {}
        req_slavik_look = str(req_prefs.get("slavik_look") or "").strip()
        if req_slavik_look:
            who_lbl = str(requester_name or "заказчик").strip()
            canon_parts.append(
                f"Постоянное предпочтение заказчика ({who_lbl}) для образа Славика: {req_slavik_look} "
                "(ПРИОРИТЕТ ВЫШЕ базовой аватарки Славика: рисуй Славика именно в этом образе, "
                "если текущий заказ явно не просит другой образ)."
            )
        req_art_style = str(req_prefs.get("art_style") or "").strip()
        if req_art_style:
            who_lbl = str(requester_name or "заказчик").strip()
            canon_parts.append(
                f"Любимый стиль артов заказчика ({who_lbl}): {req_art_style} "
                "(учитывай, если текущий заказ не задаёт другой стиль)."
            )
        _skip_default_self_look = bool(no_refs or req_slavik_look)
        _canon_slugs = ("self_drawing",) if _skip_default_self_look else ("self_drawing", "self_look")
        for slug in _canon_slugs:
            try:
                row = await self.db.get_lore(slug)
            except Exception:
                row = None
            if row and str(row.get("content") or "").strip():
                if slug == "self_look":
                    canon_parts.append(
                        f"{row.get('title') or slug} (базовый образ аватарки Славика ПО УМОЛЧАНИЮ — используй, "
                        "когда рисуешь Славика и текущий заказ НЕ задаёт ему другой пол, возраст, биологический вид или отказ от матроски/берета/банта; "
                        f"если в заказе для Славика прямо задан иной образ — рисуй строго заказанный): {str(row['content']).strip()[:800]}"
                    )
                else:
                    canon_parts.append(f"{row.get('title') or slug}: {str(row['content']).strip()[:800]}")
        recent: list[str] = []
        try:
            for r in reversed(await self.db.list_recent_art_generations(int(chat_id), limit=6)):
                plan = r.get("plan") or {}
                if plan.get("style"):
                    recent.append(f"{str(plan.get('idea') or '')[:140]} → {str(plan['style'])[:120]}")
        except Exception:
            pass
        defaults = await self._art_defaults(chat_id, requester_id, True, topic_id=topic_id)
        return "\n".join(canon_parts), recent[:4], [defaults] if defaults else []

    async def run_prompt_master(
        self,
        raw_request: str,
        chat: dict[str, Any],
        sender_name: str,
        lore_titles: list[str],
        roster_lines: Optional[list[str]] = None,
        as_sticker: bool = False,
        lore_context: Optional[list[str]] = None,
        ref_context: Optional[list[str]] = None,
        ref_notes: str = "",
        edit_mode: bool = False,
        ref_images: Optional[list[tuple[bytes, str]]] = None,
        ref_image_labels: Optional[list[str]] = None,
        order_context: str = "",
        art_canon: str = "",
        recent_styles: Optional[list[str]] = None,
        lessons: Optional[list[str]] = None,
        creative_ideas: str = "",
        creative_source: str = "",
        dossier_context: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        """The art director: turns Slavik's order into one English prompt for the image model, plus a ref plan.

        The original order, dossier and operational defaults accompany the recent visual context.
        The result includes intent, style and a checklist for visual review.
        When the references are already loaded it sees their pixels (not only short descriptions)."""
        from . import art_pipeline as _facade

        style_prefix = await self.db.get_setting("art_style_prefix", "")
        # Dedicated Art Director model: per-chat supervisor_model_override -> global art_director_model -> vision_model.
        aux_model = (
            chat.get("supervisor_model_override")
            or chat.get("aux_model_override")
            or await self.db.get_setting("aux_model", self.settings.default_aux_model)
        )
        pm_vision_model = await resolve_art_director_model(
            self.db, chat, self.settings, fallback=aux_model, include_chat_override=True
        )
        from .llm import current_ihkdev_safety_scope
        allow_nsfw = bool(chat.get("allow_nsfw", 0)) or bool(current_ihkdev_safety_scope().get("allow_nsfw", False))

        sticker_rules = (
            "- ЭТО TELEGRAM-СТИКЕР (die-cut sticker)! API передаёт `background='transparent'` + PNG. В prompt ОБЯЗАТЕЛЬНО задай: "
            "'die-cut Telegram sticker illustration, single expressive centered character with clean crisp dark outline and generous padding, "
            "isolated on a fully transparent background, crisp clean alpha edges, zero solid backdrop, no checkerboard, no scenery, no floor shadow, no border frame'. "
            "Никакого фона или нарисованной шахматки — только изолированный персонаж на полностью прозрачном фоне под 512x512 WebP!\n"
            if as_sticker else ""
        )
        ref_mode_rule = (
            "- РЕЖИМ РЕДАКТИРОВАНИЯ СУЩЕСТВУЮЩЕЙ КАРТИНКИ (edit_mode=true — GPT-Image-2 / 2.6 Edit Delta Format): "
            "сначала САМ внимательно осмотри пиксели Image 1 (РЕФЕРЕНС #1) — если в запросе указан дефект "
            "(лишняя рука/палец, две правые руки, артефакт, ошибка анатомии, текста или объекта), найди его ТОЧНОЕ место прямо на картинке "
            "(проследи каждую руку от плеча/рукава к запястью и сторону большого пальца; если старый план генерации расходится с пикселями — верь ПИКСЕЛЯМ). "
            "Строй `prompt` структурированными блоками GPT-Image-2.6: `Base Reference:` (Image 1 + роли доп. рефов Image 2..N, если есть) -> "
            "`Change:` (сразу в самом начале чётко и однозначно опиши конкретную визуальную правку и прямо разреши чисто перерисовать затронутую область: "
            "плечо, рукав, кисть, фон) -> `Preserve:` (список инвариантов из Image 1: лица, идентичности, наряды, ракурс, кадрирование, свет, цветовая температура, "
            "манера рендера и нетронутый фон/текст) -> `Constraints:` (без лишних объектов, текста, водяных знаков). "
            "Выбери ПРОСТЕЙШУЮ и анатомически чистую правку: если лишняя конечность или объект торчит неестественно / оторван от тела "
            "(например, рука из-за головы без плеча) — ПОЛНОСТЬЮ СТЕРЕТЬ именно эту оторванную лишнюю часть и прямо описать, каким чистым фоном/поверхностью "
            "заполнить освободившееся место (окно, стена, волосы и т.п.), сохранив естественные руки от плеч; НИКОГДА не пытайся «переподключить» "
            "висящую конечность через голову/тело. Если правишь «две правые руки» / «две левые руки» / вывернутую кисть у персонажа в объятии — "
            "НИКОГДА не пиши 'Preserve the original contact positions' и НИКОГДА не пытайся оставить ОБЕ руки на тех же точках ближней стороны, просто попросив перевернуть большой палец (генератор снова нарисует ту же хиральность!). "
            "Вместо этого ФИЗИЧЕСКИ ПЕРЕСТРОЙ позу проблемной руки: оставь на ближней к камере стороне ТОЛЬКО ОДНУ естественную ближнюю руку от ближнего плеча (напр. только на бедре ИЛИ только на щеке), "
            "а вторую (дальнюю) руку ПОЛНОСТЬЮ УБЕРИ с переднего плана / уведи за спину или за волосы партнёра, прямо описав чистую поверхность (волосы, челюсть, плечо, костюм) на освободившемся месте. "
            "При переносе или покое руки выбирай простейшую естественную позу (расслабленные мягко согнутые пальцы у края стола, рукава, на коленях или естественно убранную кисть) и НЕ вставляй `all 5 individual fingers` в `Change:`/`checklist:`, если заказ прямо не просит открытую растопыренную ладонь. "
            "При замене персонажа или цвета глаз в мелком кадре комикса явно задай насыщенный высококонтрастный цвет (напр. `vivid bright crimson-red irises clearly visible at small panel scale`) и прямо перекрась/убери лишние метки лица старого героя (напр. полоски-усики на щеках), не принадлежащие новому рефу. "
            "Объект правки называй по его собственным приметам и месту, а приметы соседей перечисли в `Preserve`, чтобы правка не ушла на них. "
            "Если правка просит дорисовать обрезанную в крупном плане нижнюю часть тела/ноги/обувь или расширить сцену — явно задай `zoom out / wider framing` (pull camera back to show full natural adult/teen body proportions) и НЕ пиши `keep exact tight framing` (иначе герой сожмётся в чиби-карлика!). "
            "НИКОГДА не пиши слабые оговорки вроде 'if present' / 'if any' и парализующее 'Change nothing else' — они заставляют генератор "
            "вернуть исходник без изменений.\n"
            if edit_mode
            else (
                "- РЕФЕРЕНСЫ В НОВОЙ СЦЕНЕ: изучи блок «ПРИКРЕПЛЁННЫЕ РЕФЕРЕНСЫ» и пиксели. "
                "Приоритет: 1) слова человека -> 2) ref_notes -> 3) дизайн с рефа -> 4) сцена -> 5) советник. "
                "В `References & Roles:` дай каждому (`Image 1`, `Image 2`, ...) **TAKE** (лицо, волосы, пряди, радужка, рога/уши/аксессуары, костюм, силуэт) "
                "и **IGNORE** (фон, соседи, надписи, старая поза/мем-гримаса без просьбы; при превращении шаров/колобков в сёнэн-героев впиши форму шара в IGNORE).\n"
            )
        )
        nsfw_rule = (
            "- 18+ чат: 21+, без наготы/порно/насилия; флирт и комедийные позы/захваты не стерилизуй — адаптируй в позитивный рестлерский гэг и каноничный наряд "
            "(без 'choking/forcing/without pressure/between her thighs'; в захвате ног — ТОЛЬКО фронтальный/3/4 средний план, НЕ профиль: верхний высоко на краю стола/стойки, нижний на коленях/низком табурете прямо перед ним на уровне коленей, и пиши 'stockinged knees pressed snugly inward clamping the left and right sides of his helmet like a comedic wrestling lock').\n"
            if allow_nsfw
            else "- СТРОГО SFW! Никакой эротики, наготы, фетишей и жести. Каноничный наряд персонажа остаётся каноничным.\n"
        )
        # v36.1: acting and section order belong to a new scene; an edit keeps the faces and the `Change:`-first format.
        acting_rule = (
            "- ЛИЦА: мимику меняй, только если об этом просили; тогда дай ей актёрскую задачу и 1–2 решающие черты.\n"
            if edit_mode
            else (
                "- ИГРА (от `beat` к лицам и позам): черты героя бери с рефа, выражение — из момента. "
                "Дай лицу актёрскую задачу и сравнение, к ним 1–2 решающие черты: «улыбается, как хозяин, чьи гости никак не уйдут: рот ещё держит улыбку, взгляд уже на двери». "
                "Не перечисляй брови, веки, губы и зубы подряд: все лица выйдут одинаковыми. Герои одного кадра принимают событие по-разному.\n"
                "- НЕ СТЕРИЛИЗУЙ эмоции из заказа и идей советника: циничное спокойствие, изнеможение, жалость, комедийный ужас — в полную силу, не дежурными 'sad / surprised / happy'; в шоу-комедии держи сухую невозмутимость (deadpan) против паники, не сентиментальную грусть.\n"
                "- АТМОСФЕРА через конкретику: что в воздухе (пар, пыль в луче, дождь на стекле), какие мелочи говорят о месте и истории. Чувства передавай телом: плечи, спина, руки, взгляд. "
                "Нечеловеческую форму (сосиска, кот, шар) ставь первой в `cast` и `Scene & Acting`.\n"
            )
        )
        layout_rule = "" if edit_mode else (
            "- ПОРЯДОК СЕКЦИЙ `prompt` (первые слова весят больше всего): `Scene, Medium & Mood:` с первого предложения даёт вместе живую технику с фактурой и главный кадр, дальше связно место, план и высоту камеры, слои глубины, свет и актёрский контраст. "
            "`Scene & Acting:` — КАЖДЫЙ герой отдельным абзацем (в комиксе `Panel N:`): действие всего тела, одежда, лицо, без смешения с соседом. "
            "`Hands & Contact:` — ТОЛЬКО для сложных хватов, объятий, перекрытий и крупных рук; без них хватит фразы о руках в `Scene & Acting:`. "
            "Текст не нужен — вместо `Typography:` напиши 'no text in the picture'. Тесно — сокращай руки второго плана, а не свет, фактуру и игру.\n"
        )
        sys_msg = (
            "Ты — арт-директор Славика. Его картинки должны попадать в замысел человека **С ПЕРВОГО РАЗА**, "
            "цеплять и не выглядеть типовой ИИ-картинкой. Сделай из заказа ОДИН самодостаточный английский промпт для GPT-Image-2.6: "
            "живая игра, осязаемая техника, чистая анатомия.\n"
            "ОДИНОЧНЫЕ РЕФЫ не обрезай. `crops` — ТОЛЬКО чтобы вырезать 1 героя из группового фото/сетки (2+ героя): "
            '`[{"slot": N, "operation": "isolate_subject", "subject": "имя", "reason": "multiple characters", "box": [left, top, right, bottom]}]` (координаты 0..1000). '
            "Референсы композиции/стиля не задают число героев.\n"
            "Верни СТРОГО JSON-объект:\n"
            '{"intent": "по-русски, одна фраза: чего хочет человек и какое чувство должна вызвать картинка", '
            '"idea": "одна фраза на русском — суть кадра", '
            '"style": "the real medium with its texture, 3-8 English words", '
            '"aspect_ratio": "16:9|9:16|1:1|3:2|2:3", '
            '"cast": ["in English, one line per hero: Name: FIRST every trait the order itself names (it beats the ref); THEN look from Image N (or no ref: man/woman/creature, age, hair, outfit)", "..."], '
            '"drop_ref_slots": [/* опц.: номера слотов ref_images (например [2]), которые КОНФЛИКТУЮТ с явным заказом или подтверждённым предпочтением `slavik_look` (напр., дефолтная женская аватарка Славика, когда заказан/предпочитается Славик-парень — чтобы генератор не скопировал чужой пол!); пустой [] если все рефы нужны */], '
            + (
                "" if edit_mode
                else '"beat": "по-русски: что только что случилось, кто как это принимает, на каком эмоциональном/комедийном контрасте держится кадр и что почувствует зритель; в комиксе реплика и реакция на неё стоят в одном кадре, если на этом держится шутка", '
            )
            + '"staging": ["по-русски, строка на героя (в комиксе строка на кадр): место и глубина; что делает всем телом в пик момента; разворот плеч/таза и опора; обе руки (и ноги, если в кадре/действии: видны или скрыты преградой/кадром); лицо: задача и 1–2 черты"], '
            '"prompt": "the English prompt structured for GPT-Image-2 / 2.6 in crisp labeled sections (140-260 words; longer when many panels/people/texts): '
            + (
                'Base Reference: ...\\nChange: ...\\nPreserve: ...\\nConstraints: ...'
                if edit_mode
                else 'Scene, Medium & Mood: ...\\nScene & Acting: ...\\nReferences & Roles: ... (when refs attached)\\nHands & Contact: ... (only when needed)\\nTypography: ... (only if text requested)'
            )
            + '", '
            '"checklist": ["короткое проверяемое требование", "..."]}\n'
            "КАК РАБОТАТЬ:\n"
            + sticker_rules
            + "- ПОЙМИ ПРОСЬБУ И ПОЛНОТУ: главное — слова самого человека и контекст перед заказом («ЗАКАЗ ИЗ ЧАТА»). "
            "«Заказ Славика» — его черновик: бери задумку, рефы и названных там существ/героев, а потерянные детали чата верни. "
            "В жалобах «А X не Y / почему X не Z» значит: человек ХОЧЕТ сделать X → Y/Z; сверяй смысл с заказом и не инвертируй. "
            "Если перечислены эпизоды, панели, герои или реплики — в `prompt` и `checklist` входит КАЖДЫЙ; у каждой реплики указаны говорящий и дословный текст. "
            "Пойми жанр и цель (мем, открытка, эпик, аватарка, комикс). Шутка должна читаться с одного взгляда. "
            "Зритель увидит только картинку: причина и следствие читаются из поз, мимики и взглядов, без позирования в камеру.\n"
            + acting_rule
            + "- МЕДИУМ И СВЕТ: названный человеком стиль, стиль исходника (правка/перевод) и канон фандома — закон; в продолжении серии и «в стиле рефа» сохрани линию, плотность рендера, свет и крупность плана референса. "
            "Когда стиль на твоё усмотрение, рисуй во вкусе Славика, не повторяя прошлые арты: ОДНА живая техника (гуашь, тушь/скринтон, целлулоид 90-х, плёнка 35 мм и др.) и её следы (мазок, бумага, растр, зерно), 2–3 цвета, источник и направление света. "
            "Ярлыки без фактуры ('clean cartoon forms', 'expressive modern anime') запрещены, если стиль не задан рефом; нейрослоп ('masterpiece, 8k, vibrant') и API-параметры текстом — всегда. "
            "Физика материалов: броня жёсткая, ткань со складками на сгибе, волосы/плащ поверх или за плечом.\n"
            "- ТЕЛО, РУКИ И ОККЛЮЗИИ:\n"
            "  1) Коротко для всех: опора и разворот плеч, по нему проверь 3D-ориентацию ближней/дальней руки (при развороте в профиль/3/4 явно связывай `near arm / far arm in frame` с анатомической левой/правой рукой, чтобы не перепутать стороны). Расписаны ОБЕ руки каждого героя (простое дело или чем скрыта), у видимой названа форма кисти (кулак, держит, упёрлась, расслаблена); мультяшкам и второму плану хватит одной фразы. "
            "Если в сцене парные/связанные предметы (напр. трубочка — строго внутри стакана с напитком, не в тарелке с едой; луч проектора идёт прямо в работающий экран), опиши их физическую связь явно. Локальные термины чата (напр. «колобки» и др.) раскрывай строго по переданному лору чата, не подменяя бытовым смыслом. "
            "Если на рефе/по канону нет рук и ног (колобки, шары) — НЕ дорисовывай конечности (предметы рядом, как на рефе), КРОМЕ случая, когда заказ прямо просит превратить их в людей/аниме-героев в стойках и костюмах. Необычное число пальцев/конечностей из заказа соблюдай. "
            "Герой никого не касается: двигай смело, под характер и шутку: размах, бег, прыжок. У частично видного конечности входят с той же стороны, где его тело. Зеркало за героем кажет спину, если он лицом к камере.\n"
            "  2) Подробно ТОЛЬКО для рук, которые держат предмет, обнимают или касаются, перекрыты или видны крупно: сторона и место в кадре ('her far left hand'), ладонь или тыльная сторона, положение большого пальца, контактная тень. "
            "Для перекрытой/скрещённой конечности или предмета (рука, нога, хвост, крыло) — 3D-цепочка: чьё, из какого плеча или бедра выходит, сгиб, чем перекрыто, и либо конец естественно скрыт за преградой/кадром (НЕ вытаскивай скрытую ногу/руку с другой стороны чужого тела!), либо выходит по одной возможной 3D-линии без прохода сквозь тела; "
            "каждую конечность описывай 1 раз; в тесном контакте предпочитай нескрещённые позы с разницей высоты/глубины и светом на стыке силуэтов (если герой поднимает обе руки к камере — разверни корпус фронтально/3/4, не спиной). "
            "При обхвате/держании партнёра (руками или ногами) ставь таз/плечи прямо за/над ним в пределах реальной длины конечности — без «резиновых» вытянутых ног/рук через полкадра. "
            "Рука, которую держит партнёр, уже занята — второго места у неё нет; Один предмет держит один герой, если не просили обоих. В тесном контакте руки простые, а живость в наклоне, плечах и лицах; "
            "на ближней к камере стороне партнёра лежит ОДНА рука героя, дальняя скрыта за ним, иначе выйдет большой палец левой кисти на правой руке. Заклинания 'no extra limbs/mutated fingers' не пиши.\n"
            "- УЧАСТНИКИ, КОМИКС И КАНОН: сначала заполни `cast` на каждого героя, и на безымянных тоже; по-русски «повар» мужчина, по-английски cook уже никто — Герою без рефа всегда пиши man/woman и свою внешность (одного имени и шляпы мало). Приметы из заказа главнее рефа (просили светлые волосы, а на рефе рыжие — значит светлые). Сюжет и роли бери из заказа, даже если на рефе другой момент истории. "
            "Участник с аватаркой, который есть в сюжете, действует в сцене живым человеком: не сжимай его в иконку или аватарку, если прямо не просили. "
            "Если в кадре есть холст, экран или лист — скажи, что именно на нём. В комиксе `staging` идёт как строка на КАДР, а не на героя (`Panel N:`), пузыри в порядке чтения. "
            "НИКАКИХ «картонных наблюдателей»: не клонируй одного бездействующего героя статистом по панелям — в каждой оставляй лишь тех, кто действует или реагирует в этом бите. "
            "Но отличай статистов от ПРИЧИНЫ эмоции: если в кадре реакции герой в отчаянии, печали, шоке или «понимает, с кем едет / что творится», держи в этом же кадре на среднем/заднем плане живую причину этой эмоции (например, невозмутимо продолжающих своё действие спутников), чтобы смысл и комедийный контраст читались визуально с одного взгляда, а не только буквально по тексту. "
            "Для >=4 кадров с русским текстом бери сетку 2 колонки × 2–3 ряда (<=6 кадров на лист) ради читаемых пузырей; каждый `Panel N:` начинай с крупности и ракурса. "
            "Чередуй планы и ракурсы камеры между панелями (общий → средний → крупный / через плечо), без статичного фронтального повтора. "
            "Если по сюжету герои замаскированы или инкогнито, не вешай на них спойлерные бейджи с настоящими именами до разоблачения. Для надписей/соседей на рефе реши: оставить частью костюма или убрать.\n"
            + ref_mode_rule
            + layout_rule
            + "- ТЕКСТ В КАДРЕ (Typography): в новой сцене — по смыслу, 1–5 слов в прямых \"...\" (не «ёлочки») + `without quotation marks`, "
            "с местом и `render verbatim once, no extra text`. "
            "Если текст задан (заменить, перевести, вписать) — перечисли в prompt КАЖДЫЙ элемент отдельно в \"...\" по порядку чтения (кадр, облако/табличка, чьё), не склеивая и не оставляя пустых; ники/ссылки — символ в символ.\n"
            + ("- ЧТО БРАТЬ С РЕФОВ: ты видишь сами картинки рефов. Для каждого рефа (`Image 1`, `Image 2`, ...) явно назови, что с него взять (лицо, причёска, одежда, предмет, стиль, весь кадр при правке) и что игнорировать; при правке чётко опиши изменение и чем заменить убранное, а сохранность персонажей/стиля/композиции укажи в `Preserve:` (без парализующего 'Change nothing else').\n" if edit_mode else "")
            + "- ПЕРЕВОД комикса/мема — живые разговорные реплики, шутки и звуки на русском, в размер облака.\n"
            "- CHECKLIST (6–20, по-русски): 1) главное желание; каждый элемент, реф (что узнать), текст дословно с местом; без «красиво».\n"
            + nsfw_rule
            + (f"- Обязательный стиль-префикс: {style_prefix}\n" if style_prefix else "")
        )
        canon_block = (
            "Каноны и лор чата (учитывай внешность и детали, если речь о них):\n"
            + "\n".join(f"- {c[:260]}" for c in (lore_context or [])[:4])
            + "\n"
            if lore_context else ""
        )
        dossier_block = (
            "Анкеты, границы и предпочтения участников (строго соблюдать, не обрезаются лором):\n"
            + "\n".join(f"- {d[:320]}" for d in (dossier_context or [])[:8])
            + "\n"
            if dossier_context else ""
        )
        refs_block = (
            "ПРИКРЕПЛЁННЫЕ РЕФЕРЕНСЫ (что реально изображено на каждом переданном рефе и метаданные прошлых генераций):\n"
            + "\n".join(f"- {rc[:2200]}" for rc in (ref_context or []))
            + "\n"
            if ref_context else ""
        )
        notes_clean = re.sub(r"\s+", " ", str(ref_notes or "")).strip()[:1400]
        notes_block = f"УКАЗАНИЯ ПО РЕФЕРЕНСАМ (что именно брать / что игнорировать): {notes_clean}\n" if notes_clean else ""
        order_block = (
            f"ЗАКАЗ ИЗ ЧАТА (слова человека и разговор перед заказом, это главное):\n{str(order_context).strip()}\n"
            if str(order_context or "").strip() else ""
        )
        taste_block = f"ВКУС И ОБЛИК СЛАВИКА:\n{str(art_canon).strip()[:1600]}\n" if str(art_canon or "").strip() else ""
        recent_block = (
            "ПОСЛЕДНИЕ АРТЫ ЭТОГО ЧАТА (идея → манера):\n" + "\n".join(f"- {x[:220]}" for x in (recent_styles or [])[:4]) + "\n"
            if recent_styles else ""
        )
        lessons_block = "ОПЫТ ПРОШЛЫХ АРТОВ\n" + "\n".join(lessons) + "\n" if any(lessons or ()) else ""
        ideas_clean = str(creative_ideas or "").strip()[:1400]
        ideas_src_lbl = f" ({creative_source})" if str(creative_source or "").strip() else ""
        ideas_block = (
            f"КРЕАТИВНЫЕ ИДЕИ СЦЕНЫ ОТ СОВЕТНИКА{ideas_src_lbl} (выбери более сильный режиссёрский ход; для бытовых сцен перенеси 2–3 живые бытовые детали обстановки — а в эпических/боевых не добавляй лишнюю посуду и хлам — и полный пик комедии/эмоций, не стерилизуя фактуру и контраст, но и не перебивая грозный/суровый тон заказа неуместной улыбкой; доведи до точных рефов, чистой анатомии и геометрии досягаемости; в споре со словами человека прав человек):\n{ideas_clean}\n"
            if ideas_clean else ""
        )
        user_msg = (
            f"Автор запроса: {sender_name}\n"
            f"Активные участники этого чата: {', '.join((roster_lines or [])[:25]) or 'неизвестно'}\n"
            f"Доступные карточки фандома: {', '.join(lore_titles[:20]) or 'нет'}\n"
            f"{order_block}"
            f"{taste_block}"
            f"{canon_block}"
            f"{dossier_block}"
            f"{recent_block}"
            f"{lessons_block}"
            f"{refs_block}"
            f"{ideas_block}"
            f"{notes_block}"
            f"Режим: {'РЕДАКТИРОВАНИЕ существующей картинки' if edit_mode else 'НОВАЯ СЦЕНА (следуй указаниям ref_notes; по умолчанию с рефов бери внешность персонажей)'}\n"
            f"Заказ Славика (его пересказ и черновик): {raw_request}"
        )
        content: Any = user_msg
        if ref_images:
            parts: list[dict[str, Any]] = [{"type": "text", "text": user_msg + "\n\nНиже сами картинки рефов с исходными номерами из подписей:"}]
            labels = list(ref_image_labels or [])
            for i, (raw_r, mime_r) in enumerate(ref_images):
                lbl = labels[i] if i < len(labels) else f"Image #{i + 1}"
                parts.append({"type": "text", "text": lbl[:1500]})
                parts.append(await asyncio.to_thread(_facade._vision_part, raw_r, mime_r))
            content = parts

        def _models() -> list[str]:
            if not ref_images:
                c_no_ref = [pm_vision_model]
                if not allow_nsfw and getattr(self.llm, "custom_base_url", "") and getattr(self.llm, "custom_api_key", ""):
                    c_no_ref.append("custom/gpt-6.1-terra")
                c_no_ref.extend([aux_model, "gpt-6.1-terra"])
                if allow_nsfw:
                    from .llm import is_ihkdev_strict_model
                    c_no_ref = [m for m in c_no_ref if not is_ihkdev_strict_model(m)]
                return list(dict.fromkeys(c_no_ref))
            return build_vision_fallback_chain(
                pm_vision_model, aux_model=aux_model, allow_nsfw=allow_nsfw, settings=self.settings, llm=self.llm,
            )

        note_helper = getattr(self.llm, "_note_helper", None) or (lambda *_a: None)
        # One art director for every order: on the quick setting the text-only writer ran out of room on hard scenes (22.12).
        pm_effort = "medium"
        last_err_detail = ""
        # References nobody has looked at mean a guessed prompt (17-20.12: four broken pictures of eight), so one more
        # round after a pause, then an honest failure that Slavik explains himself.
        for attempt in range(2 if ref_images else 1):
            cands = _models()
            if attempt:
                # Skip a useless 20s stall if every vision candidate is already in a long provider cooldown.
                rem_fn = getattr(self.llm, "_cooldown_remaining", None)
                if callable(rem_fn) and cands and all(float(rem_fn(m) or 0.0) > _facade.ART_DIRECTOR_RETRY_SEC + 15.0 for m in cands):
                    break
                await asyncio.sleep(_facade.ART_DIRECTOR_RETRY_SEC)
            for idx_cm, call_model in enumerate(cands):
                try:
                    pm_timeout = 75.0 if idx_cm < len(cands) - 1 else 105.0
                    res = await self.llm.chat_complete(
                        [{"role": "system", "content": sys_msg}, {"role": "user", "content": content}],
                        model=call_model,
                        temperature=0.35 if ref_images else 0.5,
                        reasoning_effort=pm_effort,
                        max_tokens=6400,
                        session_key="prompt_master",
                        # `_models()` already encodes the exact ordered fallback chain (both with and without refs).
                        allow_fallback=False,
                        timeout=pm_timeout,
                    )
                    data = _extract_json_obj(res.get("content") or "")
                    if data and isinstance(data.get("prompt"), str) and data["prompt"].strip():
                        for key, cap, lim in (("checklist", 20, 300), ("cast", 20, 300), ("staging", 14, 400)):
                            raw_list = data.get(key) if isinstance(data.get(key), list) else []
                            data[key] = [str(x).strip()[:lim] for x in raw_list if str(x).strip()][:cap]
                        for key, lim in (("intent", 300), ("idea", 300), ("style", 300), ("beat", 700)):
                            data[key] = re.sub(r"\s+", " ", str(data.get(key) or "")).strip()[:lim]
                        if not edit_mode:
                            data["prompt"] = _scene_with_cast(data["prompt"], data["cast"])
                        note_helper("art_director", call_model == pm_vision_model, "" if call_model == pm_vision_model else last_err_detail)
                        return data
                    last_err_detail = f"{call_model}: no usable plan"
                    log.warning("Prompt master %s returned no usable plan", call_model)
                except Exception as e:
                    last_err_detail = f"{call_model}: {type(e).__name__}: {str(e)[:220]}"
                    log.warning("Prompt master %s (%s) failed: %s", "vision" if ref_images else "text", call_model, e)
        note_helper("art_director", False, last_err_detail)
        if ref_images:
            raise RuntimeError(
                "Рефы сейчас некому посмотреть: модели зрения не отвечают. Вслепую не рисую, иначе герои и руки выйдут наугад. "
                "Попробуй ещё раз чуть позже."
            )
        return {
            "prompt": f"{style_prefix} {raw_request}".strip(),
            "include_sender_avatar": bool(
                re.search(r"(?<![а-яёa-z])(?:меня|со\s+мной|мою\s+ав\w*|себя)(?![а-яёa-z])", raw_request.lower())
            ),
            "participant_names": [],
            "fandom_queries": [],
            "web_ref_query": "",
            "checklist": [],
        }
