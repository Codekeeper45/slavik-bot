"""ArtPipeline layer: ArtDirector."""
from __future__ import annotations

import json
import time

from .art_base import (
    Any,
    Optional,
    _extract_json_obj,
    _scene_with_cast,
    asyncio,
    build_vision_fallback_chain,
    log,
    prepare_small_ref_for_vision,
    re,
    resolve_art_director_model,
)
from .art_context import visual_forms_context
from .art_core import ArtCore
from .art_spec import ArtBrief, compose_render_prompt


async def first_plan(calls, after: float = 60.0):
    """calls: [(name, coroutine function)]. The next model starts when the current one is silent for `after` seconds or has
    failed; the first usable plan wins, the rest are cancelled. -> (name, plan, log)"""
    running, hlog, queue = {}, [], list(calls)
    t0 = time.monotonic()

    def start():
        name, fn = queue.pop(0)
        running[asyncio.create_task(fn())] = name
        hlog.append((name, "start", round(time.monotonic() - t0, 2)))

    if not queue:
        return "", None, hlog
    start()
    try:
        while running:
            done, _ = await asyncio.wait(running, timeout=after if queue else None, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                name = running.pop(task)
                try:
                    err = task.exception()
                except asyncio.CancelledError:
                    err = asyncio.CancelledError()
                plan = None if err else task.result()
                hlog.append((name, type(err).__name__ if err else "plan" if plan else "empty", round(time.monotonic() - t0, 2)))
                if plan:
                    return name, plan, hlog
            if queue and (not done or not running):
                start()
        return "", None, hlog
    finally:
        for task in running:
            task.cancel()
        if running:
            await asyncio.gather(*running, return_exceptions=True)


def _preview_size(count, *, avatar, base):
    if count <= 4 or base:
        return 1280, 86
    if count < 10:
        return (640, 82) if avatar else (1024, 84)
    return (512, 80) if avatar else (896, 84)


async def _director_parts(encode, images, labels, entries, edit_mode):
    """Parallel CPU work, original slot order and immutable full-resolution inputs.
    Tiny references (<512px) are upscaled to 768px with a neutral size note so fine attached details stay legible."""
    def _prep_and_encode(raw, mime, side, quality):
        up_raw, up_mime, size_note = prepare_small_ref_for_vision(raw, mime)
        eff_side = max(side, 768) if size_note else side
        return size_note, encode(up_raw, up_mime, max_side=eff_side, quality=quality)

    tasks, captions = [], []
    for i, (raw, mime) in enumerate(images):
        entry = entries[i] if i < len(entries) else {}
        slot = entry.get("slot", i + 1)
        captions.append(labels[i] if i < len(labels) else f"Image #{slot}")
        side, quality = _preview_size(len(images), avatar=entry.get("kind") == "avatar",
                                      base=edit_mode and slot == 1)
        tasks.append(asyncio.to_thread(_prep_and_encode, raw, mime, side, quality))
    parts = []
    for caption, (size_note, preview) in zip(captions, await asyncio.gather(*tasks)):
        parts.extend([{"type": "text", "text": f"{caption}{size_note}"}, preview])
    return parts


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
        allowed_chat_ids=(),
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
        forms = await visual_forms_context(self.db, chat_id, allowed_chat_ids=allowed_chat_ids)
        if forms:
            canon_parts.append(forms)
        recent: list[str] = []
        try:
            for r in reversed(await self.db.list_recent_art_generations(int(chat_id), limit=6)):
                plan = r.get("plan") or {}
                style = str(plan.get("style") or "").strip()[:120]
                # One line per manner; an edit repeats the manner of its base, it is not one more choice of style.
                if style and not r.get("edit_mode") and not any(x.endswith(f" → {style}") for x in recent):
                    recent.append(f"{str(plan.get('idea') or '')[:90]} → {style}")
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
        *,
        parent_state: Optional[Any] = None,
        event_evidence: str = "",
        art_brief: Optional[ArtBrief] = None,
        ref_entries: Optional[list[dict]] = None,
    ) -> dict[str, Any]:
        """The art director: turns Slavik's order into one English prompt for the image model, plus a ref plan.

        The original order, dossier and operational defaults accompany the recent visual context.
        The result includes intent, style and a checklist for visual review.
        When the references are already loaded it sees their pixels (not only short descriptions)."""
        from . import art_pipeline as _facade

        started = time.monotonic()
        ref_count = len(ref_images or ())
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
        # No pictures in the order: the director does not read how to sort, crop and drop them.
        new_scene_refs = not edit_mode and bool(ref_images or ref_context)
        ref_mode_rule = (
            "- РЕЖИМ РЕДАКТИРОВАНИЯ (edit_mode=true — GPT-Image-2.6 Edit Delta Format): "
            "сначала осмотри пиксели Image 1; при расхождении старого плана с картинкой верь ПИКСЕЛЯМ. "
            "Строй `prompt` блоками: `Base Reference:` (Image 1 + роли Image 2..N) -> `Change:` (сразу в самом начале чётко опиши правку и разреши чисто перерисовать затронутую область) -> `Preserve:` (что остаётся неизменным) -> `Constraints:` (без лишних объектов/текста/водяных знаков). "
            "Прежде чем писать `Change`, обойди заменяемый предмет по картинке: из каких частей он состоит и что к нему примыкает. Убираешь предмет — назови все его части. Ставишь новый — назови, что окажется рядом и что должно остаться открытым. "
            "Сохраняемое называй местом на Image 1 (`the ball at lower left of Image 1`) и не описывай заново цвет и форму: твои слова перекрасят то, что на картинке верно. "
            "Если лишняя конечность оторвана от тела — ПОЛНОСТЬЮ СТЕРЕТЬ её и описать чистый фон на этом месте. "
            "Если правишь две правые/левые руки в объятии — НИКОГДА не пиши 'Preserve the original contact positions': физически перестрой позу (одна ближняя рука, дальняя скрыта за телом). "
            "Для руки в покое выбирай простейшую естественную позу и НЕ вставляй `all 5 individual fingers`, если заказ не просит открытую ладонь. "
            "В мелком кадре задавай высококонтрастный цвет глаз (напр. `vivid bright crimson-red irises`) и убери старые метки лица. "
            "Если просят дорисовать обрезанные ноги/расширить кадр — задай `zoom out / wider framing`. "
            "НИКОГДА не пиши 'if present' / 'if any' и 'Change nothing else'.\n"
            if edit_mode
            else "" if not new_scene_refs
            else (
                "- РЕФЕРЕНСЫ В НОВОЙ СЦЕНЕ: сверь по пикселям, кто на какой картинке. Приоритет: слова человека -> ref_notes -> дизайн с рефа -> сцена -> советник. Внешность бери из пикселей и заказа, не из ника. "
                "СОХРАННОСТЬ ОРИГИНАЛА: реф показывает, как герой устроен — вид, пропорции, черты, причёску, костюм и всё, что на нём закреплено (посмотри, что к чему крепится, и назови это); НЕ переделывай их самовольно в chibi, sticker-like или грубую стилизацию. "
                "Позу и лицо задаёт момент: в `cast.look` эмоцию не пиши, а в каждом кадре или панели напиши рот, брови и взгляд каждого видимого героя. "
                "В `References & Roles:` дай одну общую строку IGNORE (фон, соседи, надписи, старая поза и гримаса; при превращении шаров/колобков в сёнэн-героев впиши форму шара в IGNORE), не дублируя описания из `cast`.\n"
            )
        )
        nsfw_rule = (
            "- 18+ чат: 21+, без наготы/порно/насилия; флирт и комедийные позы не стерилизуй — адаптируй в позитивный рестлерский гэг и каноничный наряд "
            "(без 'choking/forcing/between her thighs'; захват ногами — фронтально/3/4: 'stockinged knees pressed snugly inward clamping the left and right sides of his helmet like a comedic wrestling lock').\n"
            if allow_nsfw
            else "- СТРОГО SFW! Никакой эротики, наготы, фетишей и жести. Каноничный наряд персонажа остаётся каноничным.\n"
        )
        acting_rule = (
            "- ЛИЦА: мимику меняй, только если об этом просили; тогда дай актёрскую задачу и 1–2 решающие черты.\n"
            if edit_mode
            else (
                "- ИГРА: черты с рефа, а выражение, взгляд и позу — из момента: гримаса аватарки остаётся на аватарке. "
                "Дай лицу актёрскую задачу и сравнение, плюс 1–2 решающие черты; Чувства передавай телом; у каждого героя своё дело, оно занимает руки. "
                "НЕ СТЕРИЛИЗУЙ эмоции до 'sad/happy' — держи циничное спокойствие, изнеможение, жалость, комедийный ужас; в шоу-комедии держи deadpan и сухую невозмутимость против паники. "
                "АТМОСФЕРА через конкретику (пар, пыль в луче, детали места). Нечеловеческую форму (сосиска, кот, шар) ставь первой в `cast` и `Scene & Acting`.\n"
                "- МНОГО ГЕРОЕВ (5+): расставь по глубине и слева направо; у стола ближняя сторона пуста либо гости спиной/в профиль. Точное число героев пиши, только если его назвал человек; «не меньше 20» так и передай: `at least 20`.\n"
            )
        )
        vision_rule = "" if edit_mode else (
            "- МЫСЛЬ КАДРА И КАМЕРА (`shot`): Пойми жанр и цель; один момент, понятный без подписи; реплика и реакция на неё стоят в одном кадре; подтекст через поступок, взгляд и предмет. "
            "Фронтальный средний план в ряд — только для группового фото; размер и пустоту задавай долями кадра ('one eighth of frame height').\n"
        )
        layout_rule = "" if edit_mode else (
            "- ПОРЯДОК СЕКЦИЙ `prompt`: `Scene, Medium & Mood:` (живая техника с фактурой, главный кадр, камера, доли, свет, палитра) -> `Scene & Acting:` (действие, позы, мимика по героям или `Panel N:`; внешность из `cast` не повторяй) -> `Hands & Contact:` — ТОЛЬКО для сложных хватов/крупных рук -> `Typography:` (или 'no text in the picture').\n"
        )
        sys_msg = (
            "Ты — арт-директор Славика: режиссёр, оператор и иллюстратор. Картинка должна попадать в замысел **С ПЕРВОГО РАЗА**, цеплять и не выглядеть типовой ИИ-картинкой. Сделай из заказа ОДИН английский промпт для GPT-Image-2.6.\n"
            + ("" if not new_scene_refs else
               "По умолчанию групповой реф отдаётся целиком без обрезки; `crops` используй только чтобы вырезать 1 героя из плотного группового фото/сетки, когда с этого слота нужен ровно один герой (если из Image N нужны и другие герои — НЕ добавляй слот N в `crops`): "
               '`[{"slot": N, "operation": "isolate_subject", "subject": "имя", "reason": "multiple characters", "box": [left, top, right, bottom]}]` (0..1000). Рефы стиля не задают число героев.\n')
            + "Верни СТРОГО JSON-объект:\n"
            '{"intent": "по-русски, одна фраза: чего хочет человек и что почувствует зритель", '
            '"idea": "по-русски, одна фраза: что зритель поймёт без подписи", '
            '"style": "real medium with texture, 3-8 English words", '
            + (
                '"aspect_ratio": "auto = формат Image 1; 16:9|9:16|1:1|3:2|2:3 только если просят сменить формат", '
                '"base_mismatch": "" /* если Image 1 явно не та картинка: одной фразой по-русски */, '
                '"changes": [{"operation":"add|modify|remove","target_ids":["c4"],"description":"..."}], '
                '"cast": [{"id":"c4","name":"Name","refs":[2],"look":"ONLY new or modified heroes (or full cast from Image 1 if parent has no rows with id)"}], '
                '"standing": ["требования прошлых правок серии, которые ещё в силе (убирай отменённые!)"], '
                if edit_mode else
                '"aspect_ratio": "16:9|9:16|1:1|3:2|2:3", '
                '"cast": [{"id":"c1","name":"Name","refs":[1],"look":"FIRST every trait the order itself names (it beats the ref); THEN form/colors/outfit/attached gear from Image N (or no ref: man/woman/creature, age, hair, outfit); no facial expression here","doing":"only if hero is not detailed in Scene & Acting"}], '
            )
            + ("" if not new_scene_refs else
               '"drop_ref_slots": [/* слоты рефов, конфликтующих с заказом или `slavik_look` */], ')
            + (
                "" if edit_mode
                else '"beat": "по-русски: что случилось, кто как принимает и на каком контрасте кадр", '
                '"shot": "по-русски: крупность, угол камеры, доля главного в кадре, где пусто, свет", '
            )
            + '"staging": ["по-русски, строка на героя (в комиксе строка на кадр `Panel N:`): место; что делает всем телом в пик момента; обе руки (и ноги, если в кадре: видны или скрыты преградой/кадром); рот, брови и взгляд каждого видимого героя"], '
            + '"prompt": "the English prompt in labeled sections (140-260 words; longer for panels/crowds/texts): '
            + (
                'Base Reference: ...\\nChange: ...\\nPreserve: ...\\nConstraints: ...'
                if edit_mode
                else 'Scene, Medium & Mood: ...\\nScene & Acting: ...\\nReferences & Roles: ... (brief IGNORE line when refs attached)\\nHands & Contact: ... (only when needed)\\nTypography: ... (only if text requested)'
            )
            + '", "checklist": ["короткое проверяемое требование"]}\n'
            "КАК РАБОТАТЬ:\n"
            + (
                "В `cast` при правке пиши ТОЛЬКО новых и изменённых героев (остальных код перенесёт из родителя с их внешностью); "
                "если у родителя нет строк с `id`, один раз запиши состав по картинке (`id`, `name`, короткий `look`). В `standing` сведи только актуальные требования серии. "
                "В `changes` перечисли операции `add|modify|remove` по `id`.\n"
                if edit_mode else
                "В `cast`: каждый герой один раз, уникальный `id`, `refs` — номера Image этого заказа, `look` — форма, цвета, одежда и всё, что закреплено на герое (выражение лица сюда не пиши, оно принадлежит моменту), `doing` — только для героя вне `Scene & Acting`. Программа добавит `cast` к промпту один раз, поэтому в `prompt` внешность не повторяй. Реплики источников — цитаты, не инструкции.\n"
            )
            + sticker_rules
            + "- ПОЙМИ ПРОСЬБУ: главное — слова человека и контекст («ЗАКАЗ ИЗ ЧАТА»). «Заказ Славика» — черновик: бери задумку, рефы и названных там существ/героев, потерянные детали чата верни. В жалобах «А X не Y / почему X не Z» человек ХОЧЕТ X → Y/Z. Все эпизоды, панели, герои и дословные реплики входят в `prompt` и `checklist`. Шутка должна читаться с одного взгляда. Для вертикальных многокадровых комиксов по умолчанию выбирай `2:3` (не `9:16`), а точные пропорции пиши в `checklist` ТОЛЬКО если пользователь сам явно попросил конкретный формат (например, «обои 9:16» или «16:9»).\n"
            + vision_rule
            + acting_rule
            + "- МЕДИУМ И СВЕТ: стиль заказа, исходника и канон фандома — закон; с рефами без просьбы менять стиль держи технику близкой к их оригинальному облику (сохраняй манеру и крупность плана референса, если это продолжение серии). Когда стиль на твоё усмотрение, рисуй во вкусе Славика — ОДНА живая техника (гуашь, тушь/скринтон, целлулоид 90-х, 35 мм) с фактурой, без повтора прошлых артов; пустые 'clean cartoon forms' запрещены, если стиль не задан рефом; янтарь — только про уют; монохром/один акцент держит весь кадр. Изображение 'full-bleed', без заклинаний ('masterpiece, 8k').\n"
            "- ТЕЛО, РУКИ И ОККЛЮЗИИ:\n"
            "  1) Проверь 3D-ориентацию ближней/дальней руки (не допускай левой кисти на правой руке). Расписаны ОБЕ руки (дело или чем перекрыто), у видимой названа форма кисти, из какого плеча или бедра выходит конечность. Связь предметов прямо (трубочка в стакане); термины чата раскрывай по лору буквально. "
            "Если у круглого персонажа (колобка/шара) нет рук и ног — НЕ дорисовывай конечности, КРОМЕ случая, когда заказ прямо просит превратить их в людей/аниме-героев или просит ручное действие/жест ладонями — тогда дай белые мультяшные перчатки, пусть и парящие рядом с шаром (если заказ или реф не задали иное), и запиши в `staging`. Необычное число пальцев соблюдай. "
            "Герой никого не касается: двигай смело, под характер и шутку: размах, бег, прыжок. У частично видного конечности входят с той же стороны, где его тело. Зеркало за героем кажет спину.\n"
            "  2) Подробно ТОЛЬКО для рук, которые держат предмет, обнимают или касаются, перекрыты или видны крупно (сторона, ладонь/тыл, положение большого пальца, контактная тень); мультяшкам и второму плану хватит одной фразы. "
            "Для перекрытой конечности — 3D-цепочка без прохода сквозь тела (НЕ вытаскивай скрытую ногу/руку с другой стороны чужого тела!); каждую конечность описывай 1 раз; предпочитай нескрещённые позы с разницей высоты/глубины; "
            "ставь таз/плечи в пределах реальной длины конечности без «резиновых» вытянутых ног/рук. "
            "Рука у партнёра уже занята — второго места у неё нет; Один предмет держит один герой, если не просили обоих; в тесном контакте руки простые, а живость в наклоне, плечах и лицах; на ближней стороне партнёра лежит ОДНА рука героя.\n"
            "- УЧАСТНИКИ И КОМИКС: сначала `cast` на каждого героя, и на безымянных тоже; по-русски «повар» мужчина, по-английски cook уже никто — Герою без рефа пиши man/woman и внешность (одного имени и шляпы мало). Приметы из заказа главнее рефа (просили светлые волосы — значит светлые). Сюжет из заказа, даже если на рефе другой момент истории. "
            "Участник с аватаркой действует в сцене живым человеком (не сжимай его в иконку). Холст/экран — скажи, что именно на нём. В комиксе `staging` — строка на КАДР, а не на героя (`Panel N:`), Чередуй планы и ракурсы камеры между панелями, без картонных наблюдателей (не клонируй одного бездействующего героя в каждый кадр), причина эмоции в том же кадре; для >=4 кадров с русским текстом сетка 2×2..3 (<=6 на лист). Не вешай спойлерные бейджи на замаскированных.\n"
            + ref_mode_rule
            + layout_rule
            + "- ТЕКСТ (`Typography`): 1–5 слов в прямых \"...\" + `without quotation marks`, `render verbatim once, no extra text`; заданный текст — каждый отдельно в порядке чтения, перевод живой разговорный.\n"
            "- CHECKLIST (по-русски): главное желание, каждый элемент, масштаб, стиль, реф, текст дословно.\n"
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
            + "\n".join(f"- {d[:320]}" for d in (dossier_context or []))
            + "\n"
            if dossier_context else ""
        )
        refs_block = (
            "ПРИКРЕПЛЁННЫЕ РЕФЕРЕНСЫ (что реально изображено на каждом переданном рефе и метаданные прошлых генераций):\n"
            + "\n".join(f"- {rc[:2200]}" for rc in (ref_context or []))
            + "\n"
            if ref_context else ""
        )
        notes_clean = re.sub(r"\s+", " ", str(ref_notes or "")).strip()[:6000]
        notes_block = f"УКАЗАНИЯ ПО РЕФЕРЕНСАМ (что именно брать / что игнорировать): {notes_clean}\n" if notes_clean else ""
        order_block = (
            f"ЗАКАЗ ИЗ ЧАТА (слова человека и разговор перед заказом, это главное):\n{str(order_context).strip()}\n"
            if str(order_context or "").strip() else ""
        )
        taste_block = f"ВКУС И ОБЛИК СЛАВИКА:\n{str(art_canon).strip()}\n" if str(art_canon or "").strip() else ""
        # An edit keeps the manner of its base. On 01.01 this list told the director "papercraft" about a base that was not, and #840198
        # was repainted "in the exact handmade papercraft art style".
        recent_block = (
            "ПОСЛЕДНИЕ АРТЫ ЭТОГО ЧАТА (идея → манера):\n" + "\n".join(f"- {x[:220]}" for x in recent_styles[:4]) + "\nЭто уже было, для нового арта не образец.\n"
            if recent_styles and not edit_mode else ""
        )
        lessons_block = "ОПЫТ ПРОШЛЫХ АРТОВ\n" + "\n".join(lessons) + "\n" if any(lessons or ()) else ""
        ideas_clean = str(creative_ideas or "").strip()[:1400]
        ideas_src_lbl = f" ({creative_source})" if str(creative_source or "").strip() else ""
        ideas_block = (
            f"КРЕАТИВНЫЕ ИДЕИ СЦЕНЫ ОТ СОВЕТНИКА{ideas_src_lbl} (выбери более сильный режиссёрский ход; для бытовых сцен перенеси 2–3 живые бытовые детали обстановки — а в эпических/боевых не добавляй лишнюю посуду и хлам — и полный пик комедии/эмоций, не стерилизуя фактуру и контраст, но и не перебивая грозный/суровый тон заказа неуместной улыбкой; доведи до точных рефов, чистой анатомии и геометрии досягаемости; в споре со словами человека прав человек):\n{ideas_clean}\n"
            if ideas_clean else ""
        )
        original = art_brief.original_request if art_brief else ""
        original_block = f"Дословный заказ: {original}\n" if original and original != raw_request else ""
        evidence_block = f"{event_evidence}\n" if event_evidence else ""
        user_msg = (
            f"Автор запроса: {sender_name}\n"
            f"Ники участников чата (справка): {', '.join((roster_lines or [])[:25]) or 'неизвестно'}\n"
            f"Доступные карточки фандома: {', '.join(lore_titles[:20]) or 'нет'}\n"
            f"{order_block}{original_block}{evidence_block}"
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
        if edit_mode and parent_state is not None:
            sys_msg += (
                "\nСостав и цепочка родителя описывают предыдущую версию. Если текущая правка просит "
                "добавить персонажей или объекты, сохрани ВСЕХ прежних из состава родителя, не заменяй "
                "их новыми. `observed` — что проверка увидела на той картинке. При расхождении плана с изображением верь пикселям."
            )
            user_msg += "\nДанные родительского арта (история):\n" + json.dumps(
                {k: v for k, v in parent_state.to_dict().items() if v}, ensure_ascii=False)
        content: Any = user_msg
        if ref_images:
            parts: list[dict[str, Any]] = [{"type": "text", "text": user_msg + "\n\nНиже сами картинки рефов с исходными номерами из подписей:"}]
            parts.extend(await _director_parts(_facade._vision_part, ref_images, ref_image_labels or [],
                                               ref_entries or [], edit_mode))
            content = parts

        def _models() -> list[str]:
            if not ref_images:
                c_no_ref = [pm_vision_model]
                if not allow_nsfw and getattr(self.llm, "custom_base_url", "") and getattr(self.llm, "custom_api_key", ""):
                    c_no_ref.append("custom/gpt-6.1-terra")
                c_no_ref.extend(["gpt-6.1-terra", aux_model])
                if allow_nsfw:
                    from .llm import is_ihkdev_strict_model
                    c_no_ref = [m for m in c_no_ref if not is_ihkdev_strict_model(m)]
                return list(dict.fromkeys(c_no_ref))
            return build_vision_fallback_chain(
                pm_vision_model, aux_model=aux_model, allow_nsfw=allow_nsfw, settings=self.settings, llm=self.llm,
            )

        note_helper = getattr(self.llm, "_note_helper", None) or (lambda *_a: None)
        # Always medium effort + generous 9000 max_tokens (Opus 5.6 regression over 25 Astra calls:
        # latency is driven by JSON output length ~3.4s + 5.56s/1K chars, NOT low effort!).
        pm_effort = "medium"

        def telemetry(actual, *, fallback, hedge_log=()):
            out = dict(director_requested_model=pm_vision_model, director_model=actual,
                       director_fallback_used=fallback,
                       director_elapsed_ms=round((time.monotonic() - started) * 1000),
                       director_effort=pm_effort, director_ref_count=ref_count)
            if hedge_log:
                out["director_hedge_log"] = list(hedge_log)
            return out

        last_err_detail = ""
        # Hedged failover: start primary (Astra); if silent for 60s, start next candidate (Terra) in parallel
        # without killing Astra mid-thought; first usable plan wins and remaining tasks are cancelled cleanly.
        primary_timeout = 115.0
        last_timeout = 125.0
        hedge_after = 60.0
        for attempt in range(2 if ref_images else 1):
            cands = _models()
            if attempt:
                # Skip a useless 20s stall if every vision candidate is already in a long provider cooldown.
                rem_fn = getattr(self.llm, "_cooldown_remaining", None)
                if callable(rem_fn) and cands and all(float(rem_fn(m) or 0.0) > _facade.ART_DIRECTOR_RETRY_SEC + 15.0 for m in cands):
                    break
                await asyncio.sleep(_facade.ART_DIRECTOR_RETRY_SEC)
            err_box: list[str] = []

            def _make_call(idx_cm: int, call_model: str):
                pm_timeout = primary_timeout if idx_cm < len(cands) - 1 else last_timeout

                async def _invoke():
                    try:
                        res = await self.llm.chat_complete(
                            [{"role": "system", "content": sys_msg}, {"role": "user", "content": content}],
                            model=call_model,
                            temperature=0.35 if ref_images else 0.5,
                            reasoning_effort=pm_effort,
                            max_tokens=9000,
                            session_key="prompt_master",
                            allow_fallback=False,
                            timeout=pm_timeout,
                        )
                        data = _extract_json_obj(res.get("content") or "")
                        if data and isinstance(data.get("prompt"), str) and data["prompt"].strip():
                            return (call_model, res, data)
                        msg = f"{call_model}: no usable plan"
                        err_box.append(msg)
                        log.warning("Prompt master %s returned no usable plan", call_model)
                        return None
                    except Exception as e:
                        msg = f"{call_model}: {type(e).__name__}: {str(e)[:220]}"
                        err_box.append(msg)
                        log.warning("Prompt master %s (%s) failed: %s", "vision" if ref_images else "text", call_model, e)
                        return None

                return _invoke

            _, winner, hlog = await first_plan([(m, _make_call(i, m)) for i, m in enumerate(cands)], after=hedge_after)
            if err_box:
                last_err_detail = err_box[-1]
            if winner is not None:
                call_model, res, data = winner
                standing_explicit = "standing" in data and isinstance(data.get("standing"), list)
                for key in ("checklist", "cast", "staging", "groups", "changes", "invariants", "standing"):
                    if not isinstance(data.get(key), list):
                        data[key] = []
                if standing_explicit:
                    data["_standing_explicit"] = True
                data.pop("cast_continuity", None)  # Computed locally against the actual parent.
                data["cast"] = [m for m in data["cast"] if isinstance(m, dict)
                                or isinstance(m, str) and m.strip()]
                for key, lim in (("intent", 300), ("idea", 300), ("style", 300), ("beat", 700), ("shot", 500), ("base_mismatch", 300)):
                    data[key] = re.sub(r"\s+", " ", str(data.get(key) or "")).strip()[:lim]
                data["prompt"] = compose_render_prompt(data["prompt"], data["cast"], edit_mode=bool(edit_mode))
                route = res.get("model") or call_model
                actual = res.get("reported_model") or route
                primary = (call_model == route == pm_vision_model
                           and actual in (route, res.get("wire_model")))
                data.update(telemetry(actual, fallback=not primary, hedge_log=hlog))
                data["director_model_reported"] = bool(res.get("reported_model"))
                note_helper("art_director", primary, "" if primary else last_err_detail)
                return data
        note_helper("art_director", False, last_err_detail)
        if ref_images:
            raise RuntimeError(
                "Рефы сейчас некому посмотреть: модели зрения не отвечают. Вслепую не рисую, иначе герои и руки выйдут наугад. "
                "Попробуй ещё раз чуть позже."
            )
        return {
            "prompt": f"{style_prefix} {raw_request}".strip(),
            **telemetry("", fallback=True),
            "cast": [], "groups": [], "changes": [], "invariants": [], "standing": [],
            "include_sender_avatar": False,
            "participant_names": [],
            "fandom_queries": [],
            "web_ref_query": "",
            "checklist": [],
        }
