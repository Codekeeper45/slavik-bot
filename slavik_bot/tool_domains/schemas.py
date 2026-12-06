"""Compact, byte-stable OpenAI tool schemas for Slavik Bot (50 tools, v9.6).

Re-exported by `slavik_bot.tools.TOOL_SCHEMAS` for full backwards compatibility.
Descriptions are kept crisp and cache-stable (~23-25k chars total) without dropping
any tool, parameter, or behavioral invariant.
"""
from __future__ import annotations

from typing import Any

TOOL_SCHEMAS: list[dict[str, Any]] = [
    # ---- 1. PERSISTENT IPYTHON SANDBOX & COMPACTED HANDLE READER ----
    {
        "type": "function",
        "function": {
            "name": "python_repl",
            "description": (
                "КОГДА: графики/гифки-гонки, сложная стата, PDF/Excel/Word, монтаж фото/видео, OCR, математика, код (не для простого текста и не вместо chat_analytics). "
                "Docker IPython (1024МБ RAM, 2 CPU, /workspace 250МБ, сеть=none, vars/файлы живут; [СРЕДА КОНТЕЙНЕРА]). "
                "`show`/`save_image` локально; отправка: `send_photo`/`send_file(..., as_gif=True)`/`send_album`/`send_voice`/`send_sticker_file`. "
                "Хелперы: `read_skill`, `clean_plot_label`, `ocr_boxes`, `inpaint_region`, `find_fonts`, `draw_grid`, `make_contact_sheet`, `inspect_image`, `env_info`, `help_api`, `chat_*`, `download_chat_media`, `generate_image`, `web_*`, `tavily.*`. "
                "НЕ зови `glob('/**', recursive=True)` — только `/workspace` и `/skills`. Заданы CHAT_ID, SENDER_ID, SENDER_NAME, MSG_ID, WORKSPACE."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "code": {"type": "string", "description": "Python-код (объединяй шаги; тяжёлые данные кэшируй в /workspace)."},
                },
                "required": ["code"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_tool_result",
            "description": "КОГДА: в истории виден сжатый хэндл 'res#N' и нужно дочитать полный вывод по offset/limit.",
            "parameters": {
                "type": "object",
                "properties": {
                    "handle": {"type": "string"},
                    "offset": {"type": "integer", "default": 0},
                    "limit": {"type": "integer", "default": 4500},
                },
                "required": ["handle"],
            },
        },
    },
    # ---- 2. MULTIMODAL ART, STICKERS & VOICE ----
    {
        "type": "function",
        "function": {
            "name": "generate_art",
            "description": (
                "КОГДА: нарисовать/отредактировать арт, мем или стикер (as_sticker=true → 512x512 WebP). До 6 за ход: арты и send_web_image после них — один альбом. "
                "Передавай рефы (ref_media_ids/ref_msg_ids/ref_urls/participant_names) и ref_notes; для правки ставь edit_mode=true."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "prompt": {"type": "string"},
                    "as_sticker": {"type": "boolean", "default": False},
                    "sticker_emoji": {"type": "string"},
                    "participant_names": {"type": "array", "items": {"type": "string"}},
                    "include_sender_avatar": {"type": "boolean"},
                    "ref_msg_ids": {"type": "array", "items": {"type": "integer"}},
                    "ref_media_ids": {"type": "array", "items": {"type": "integer"}, "description": "media_id из сейфа (НЕ #msg_id)."},
                    "ref_urls": {"type": "array", "items": {"type": "string"}},
                    "ref_notes": {"type": "string", "description": "Что брать с каждого рефа, а что игнорировать."},
                    "no_refs": {"type": "boolean", "description": "Совсем без рефов."},
                    "edit_mode": {"type": "boolean", "default": False},
                },
                "required": ["prompt"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "generate_sticker_set",
            "description": "КОГДА: набор 4 (2x2) или 6 (3x2) стикеров в едином стиле (512x512 WebP → пак Славика). Передавай рефы; custom_pack_title='' по умолч.",
            "parameters": {
                "type": "object",
                "properties": {
                    "prompt": {"type": "string"},
                    "count": {"type": "integer", "enum": [4, 6], "default": 4},
                    "emotions": {"type": "array", "items": {"type": "string"}},
                    "participant_names": {"type": "array", "items": {"type": "string"}},
                    "include_sender_avatar": {"type": "boolean", "default": False},
                    "ref_msg_ids": {"type": "array", "items": {"type": "integer"}},
                    "ref_media_ids": {"type": "array", "items": {"type": "integer"}},
                    "ref_urls": {"type": "array", "items": {"type": "string"}},
                    "custom_pack_title": {"type": "string"},
                },
                "required": ["prompt"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "find_chat_references",
            "description": (
                "КОГДА: найти рефы ИЗ ЭТОГО ЧАТА и стикерпаков по имени/внешности (история + транслит). "
                "Несколько персонажей: queries=['Имя1','Имя2']; verify_canon=true осматривает кандидатов глазами."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "queries": {"type": "array", "items": {"type": "string"}},
                    "appearance": {"type": "string"},
                    "verify_canon": {"type": "boolean", "default": False},
                    "on_image_text": {"type": "string"},
                    "precision": {"type": "string", "enum": ["strict", "creative"], "default": "strict"},
                    "ref_type": {"type": "string", "enum": ["any", "canon", "fanart"], "default": "any"},
                    "sender": {"type": "string"},
                    "media_kind": {"type": "string", "enum": ["all", "sticker", "photo"], "default": "all"},
                    "pack_names": {"type": "array", "items": {"type": "string"}},
                    "topic_ids": {"type": "array", "items": {"type": "string"}},
                    "prefer_canon": {"type": "boolean", "default": False},
                    "include_self_generated": {"type": "boolean", "default": True},
                    "limit": {"type": "integer", "default": 6},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "send_voice",
            "description": (
                "КОГДА: просят ГС/войс, озвучить или спеть. Движок: Fish Audio (s2.1-pro-free; резерв Gemini TTS). "
                "Нужный голос найди через voice_settings(action='search'). "
                "Для песни предпочтительно найти/знать точный куплет (web_search/web_extract) и передать его прямо в text с [singing] — так ты полностью контролируешь каждое слово; "
                "lyrics_query — только запасной автопоиск. Теги в text: [chuckle], [laugh], [whisper], [sigh], [excited], [sad], [singing], [pause]."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "Текст для озвучки (или вступление, если задан lyrics_query)."},
                    "lyrics_query": {"type": "string", "description": "Название песни и исполнитель для автоподгрузки куплета на сервере и исполнения голосом (напр. 'Король и Шут — Кукла колдуна')."},
                    "voice_id": {"type": "string", "description": "32-hex ID Fish Audio (или имя)."},
                    "style": {"type": "string"},
                    "scene": {"type": "string"},
                    "pace": {"type": "string"},
                    "accent": {"type": "string"},
                    "speakers": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {"name": {"type": "string"}, "voice": {"type": "string"}},
                            "required": ["name", "voice"],
                        },
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "voice_settings",
            "description": "КОГДА: найти голос в каталоге Fish Audio (action='search') или сменить постоянный голос чата (action='select', Owner/ЛС).",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["search", "select"]},
                    "query": {"type": "string"},
                    "provider": {"type": "string", "enum": ["fish", "gemini"]},
                    "language": {"type": "string"},
                    "voice_id": {"type": "string"},
                    "style": {"type": "string"},
                },
                "required": ["action"],
            },
        },
    },
    # ---- 3. MEDIA VAULT, STICKERS, REACTIONS & CHAT ACTIONS ----
    {
        "type": "function",
        "function": {
            "name": "media_vault",
            "description": "КОГДА: Медиа-сейф и Фандом-БД: save_chat (#msg_id), save_web (url), list (поиск), send (media_id), fandom (арт персонажа).",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["save_chat", "save_web", "list", "send", "fandom"]},
                    "message_id": {"type": "integer"},
                    "url": {"type": "string"},
                    "media_id": {"type": "integer"},
                    "query": {"type": "string"},
                    "title": {"type": "string"},
                    "tags": {"type": "string"},
                    "note": {"type": "string"},
                    "caption": {"type": "string"},
                    "limit": {"type": "integer", "default": 15},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "send_sticker",
            "description": "КОГДА: кинуть уместный стикер со всех стикерпаков твоего аккаунта — по doc_id ИЛИ сразу по смыслу/эмодзи/паку (query, emoji, pack).",
            "parameters": {
                "type": "object",
                "properties": {
                    "doc_id": {"type": "integer"},
                    "query": {"type": "string"},
                    "emoji": {"type": "string"},
                    "pack": {"type": "string"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "sticker_pack",
            "description": "КОГДА: ссылка/число стикеров пака Славика (info) ИЛИ добавить готовое фото/стикер #message_id в пак (add). Новые стикеры рисуй через generate_art.",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["info", "add"]},
                    "message_id": {"type": "integer"},
                    "emoji": {"type": "string"},
                    "description": {"type": "string"},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "video_to_meme",
            "description": "КОГДА: кружок/видео/GIF → мем-гифка или видео-стикер (.webm VP9 ≤3с) с сабами (subtitle_text='auto' расшифрует речь). Не лезь за этим в python_repl.",
            "parameters": {
                "type": "object",
                "properties": {
                    "message_id": {"type": "integer"},
                    "output_format": {"type": "string", "enum": ["gif", "video_sticker"], "default": "gif"},
                    "subtitle_text": {"type": "string", "default": "auto"},
                    "top_text": {"type": "string"},
                    "start_sec": {"type": "number", "default": 0},
                    "duration_sec": {"type": "number"},
                    "add_to_pack": {"type": "boolean", "default": True},
                    "emoji": {"type": "string", "default": "😂"},
                    "circle_mask": {"type": "boolean"},
                    "caption": {"type": "string"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "react_to_message",
            "description": "КОГДА: поставить (emoji) или снять (remove=true) свою эмодзи-реакцию на #message_id. Быстрый тег в ответе: [react: 🔥] / [react #id: 🤡] / [react #id: remove].",
            "parameters": {
                "type": "object",
                "properties": {
                    "message_id": {"type": "integer"},
                    "emoji": {"type": "string"},
                    "remove": {"type": "boolean"},
                },
                "required": ["message_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "reply_to_message",
            "description": "КОГДА: ТОЛЬКО ответить ДРУГОМУ участнику, админу (target_user='админ') или на старое #msg_id. НЕ зови для текущего собеседника и не реплай себе.",
            "parameters": {
                "type": "object",
                "properties": {
                    "message_id": {"type": ["integer", "string"]},
                    "target_user": {"type": "string"},
                    "text": {"type": "string"},
                    "quote_text": {"type": "string"},
                },
                "required": ["text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "chat_update",
            "description": (
                "КОГДА: ТОЛЬКО в начале (шаг 1 параллельно с тяжёлым тулом) или в середине долгой задачи (фраза ≤160 симв., макс 1 в строгих чатах / 3 в обычных). "
                "НИКОГДА не вызывай перед финальным ответом и НЕ на быстрых ответах."
            ),
            "parameters": {
                "type": "object",
                "properties": {"text": {"type": "string"}},
                "required": ["text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "delete_my_message",
            "description": "КОГДА: удалить СВОИ сообщения (last_n=N или msg_ids); move_to_topic — перенести в раздел.",
            "parameters": {
                "type": "object",
                "properties": {
                    "msg_ids": {"type": "array", "items": {"type": "integer"}},
                    "last_n": {"type": "integer", "default": 1},
                    "query": {"type": "string"},
                    "move_to_topic": {"type": "integer"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "check_my_quota",
            "description": "КОГДА: проверить лимит сообщений/артов участника или дневной бюджет чата (read-only).",
            "parameters": {
                "type": "object",
                "properties": {"target_user": {"type": "string"}},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "manage_self_settings",
            "description": "КОГДА: Owner меняет ЧС, лимиты, настройки. quieter: админ/Owner просит реже вклиниваться.",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["ignore_add", "ignore_remove", "ignore_list", "update_chat", "update_global", "get_settings", "reset_limits", "adjust_user_limit", "quieter"],
                    },
                    "target": {"type": "string"},
                    "reason": {"type": "string"},
                    "settings": {"type": "object"},
                },
                "required": ["action"],
            },
        },
    },
    # ---- 4. FULL-HISTORY CHAT INSPECTION, ANALYTICS, TOPICS & SEARCH ----
    {
        "type": "function",
        "function": {
            "name": "chat_topics",
            "description": "КОГДА: узнать список разделов (topic_id + названия) в супергруппе-форуме.",
            "parameters": {
                "type": "object",
                "properties": {"limit": {"type": "integer", "default": 40}},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "chat_read_history",
            "description": "КОГДА: хронология чата напрямую от #1: первое сообщение (mode='oldest', sender=...), последние N (mode='latest'), срез дат/ID (mode='range'), 1 сообщ. (mode='message').",
            "parameters": {
                "type": "object",
                "properties": {
                    "mode": {"type": "string", "enum": ["oldest", "latest", "range", "message"], "default": "oldest"},
                    "limit": {"type": "integer", "default": 30},
                    "order": {"type": "string", "enum": ["oldest", "newest"]},
                    "message_id": {"type": "integer"},
                    "after_id": {"type": "integer"},
                    "before_id": {"type": "integer"},
                    "date_from": {"type": "string"},
                    "date_to": {"type": "string"},
                    "period": {"type": "string"},
                    "sender": {"type": "string"},
                    "topic_ids": {"type": "array", "items": {"type": "string"}},
                    "include_service": {"type": "boolean", "default": False},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "chat_search",
            "description": "КОГДА: найти упоминания/цитаты/мемы/ники/медиа по словам во всей истории до #1 (queries=[...] до 5 синонимов, deep=true, sender, даты, topic_ids).",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "queries": {"type": "array", "items": {"type": "string"}},
                    "deep": {"type": "boolean", "default": False},
                    "reverse": {"type": "boolean", "default": False},
                    "before_id": {"type": "integer"},
                    "min_id": {"type": "integer"},
                    "sender": {"type": "string"},
                    "date_from": {"type": "string"},
                    "date_to": {"type": "string"},
                    "period": {"type": "string"},
                    "exact": {"type": "boolean", "default": False},
                    "regex": {"type": "boolean", "default": False},
                    "case_sensitive": {"type": "boolean", "default": False},
                    "media_filter": {"type": "string", "enum": ["all", "photo", "document", "voice", "video"]},
                    "topic_ids": {"type": "array", "items": {"type": "string"}},
                    "limit": {"type": "integer"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "count_mentions",
            "description": "КОГДА: «сколько раз / кто чаще упоминал X» по всей истории чата/форума — точное число + топ авторов и топиков.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "queries": {"type": "array", "items": {"type": "string"}},
                    "topic_ids": {"type": "array", "items": {"type": "string"}},
                    "sender": {"type": "string"},
                    "max_scan": {"type": "integer", "default": 3000},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "chat_read_context",
            "description": "КОГДА: прочитать переписку ДО и ПОСЛЕ одного или сразу нескольких (message_ids до 6) найденных #message_id + родителей реплаев за 1 вызов.",
            "parameters": {
                "type": "object",
                "properties": {
                    "message_id": {"type": "integer"},
                    "message_ids": {"type": "array", "items": {"type": "integer"}, "description": "До 6 опорных #msg_id за один батч-вызов (соседние окна склеиваются)."},
                    "before": {"type": "integer", "default": 8},
                    "after": {"type": "integer", "default": 8},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "chat_inspect_image",
            "description": "КОГДА: глазами рассмотреть 1 или сразу до 6 (message_ids / media_ids -> 1 контакт-лист VLM!) фото, мемов, стикеров, графиков, видео/GIF (3 кадра) из чата, сейфа или `/workspace`. Всегда объединяй несколько кандидатов в message_ids=[...] за 1 вызов!",
            "parameters": {
                "type": "object",
                "properties": {
                    "message_id": {"type": "integer"},
                    "message_ids": {"type": "array", "items": {"type": "integer"}, "description": "До 6 #msg_id с картинками — склеит контакт-лист и проверит все за 1 Vision-вызов."},
                    "media_id": {"type": "integer", "description": "ID из медиа-сейфа (ref_media_ids)."},
                    "media_ids": {"type": "array", "items": {"type": "integer"}, "description": "До 6 ID из медиа-сейфа за 1 Vision-вызов."},
                    "file_path": {"type": "string"},
                    "question": {"type": "string"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "chat_analytics",
            "description": (
                "КОГДА: быстрая локальная статистика чата (топ авторов, готовый рейтинг полуночников 00–05 и жаворонков 06–11, пики часов, пары ответов — всё за 1 вызов!) "
                "ИЛИ глубокий профиль участника ИЛИ точный подсчёт terms с границами слова. Недостающий период дозагружает сам (`coverage`)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "target_user": {"type": "string"},
                    "period": {"type": "string", "enum": ["today", "yesterday", "last_24h", "last_3d", "last_7d", "last_30d", "all"], "default": "last_7d"},
                    "date_from": {"type": "string"},
                    "date_to": {"type": "string"},
                    "terms": {"type": "array", "items": {"type": "string"}},
                    "top_n": {"type": "integer", "default": 12},
                    "include_bots": {"type": "boolean", "default": False},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "chat_ant_search",
            "description": "КОГДА: найти эпизод/тему ПО СМЫСЛУ без точных слов. Decision-1 читает до 6000 сообщ. из Telegram + давних кандидатов с соседями, отдаёт #msg_id. Неделя живого чата: limit 3000–6000.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "period": {"type": "string", "default": "recent"},
                    "date_from": {"type": "string"},
                    "date_to": {"type": "string"},
                    "sender": {"type": "string"},
                    "topic_ids": {"type": "array", "items": {"type": "string"}},
                    "limit": {"type": "integer"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_chat_digest",
            "description": "КОГДА: «что было за вчера/неделю / дайджест / что пропустил» — сжимает реальную историю (до 3000 сообщ., focus, topic_ids).",
            "parameters": {
                "type": "object",
                "properties": {
                    "period": {"type": "string", "default": "recent"},
                    "date_from": {"type": "string"},
                    "date_to": {"type": "string"},
                    "focus": {"type": "string"},
                    "topic_ids": {"type": "array", "items": {"type": "string"}},
                    "limit": {"type": "integer", "default": 200},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "hybrid_search",
            "description": "КОГДА: быстрый семантический + FTS5 поиск по локальному архиву чата, памяти и сейфу (когда chat_search промахивается). Пусто ≠ не было: дальше chat_ant_search.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "kinds": {"type": "string", "enum": ["all", "msg", "memory_item", "vault"]},
                    "period": {"type": "string"},
                    "topic_ids": {"type": "array", "items": {"type": "string"}},
                    "limit": {"type": "integer"},
                },
                "required": ["query"],
            },
        },
    },
    # ---- 5. UNIFIED COGNITIVE MEMORY, REMINDERS, GAMES, PRIVACY & SKILLS ----
    {
        "type": "function",
        "function": {
            "name": "recall",
            "description": "КОГДА: вспомнить факты, ситуации, портреты, мемы/лор, обещания ИЛИ свои прошлые шаги (lane='my_trace'). Проверяй до «не помню».",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "lane": {"type": "string", "enum": ["all", "facts", "situations", "portraits", "open_loops", "lessons", "lore", "my_trace"]},
                    "mode": {"type": "string", "enum": ["lite", "pro", "ultra"]},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "memory_open",
            "description": "КОГДА: раскрыть одну или сразу несколько (refs до 6) записей памяти по ref (#id): summary, sources (#msg_id), versions или related.",
            "parameters": {
                "type": "object",
                "properties": {
                    "ref": {"type": "string"},
                    "refs": {"type": "array", "items": {"type": "string"}, "description": "Список ref (до 6) за один вызов."},
                    "view": {"type": "string", "enum": ["summary", "sources", "versions", "related"], "default": "summary"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "remember",
            "description": "КОГДА: тихо зафиксировать важный факт/мем/ситуацию/обещание/урок или заметку в портрет участника (kind='portrait_note' + target_user). Без отчёта в чат.",
            "parameters": {
                "type": "object",
                "properties": {
                    "statement": {"type": "string"},
                    "family": {"type": "string", "enum": ["atomic", "situation", "culture", "experience", "portrait"], "default": "atomic"},
                    "kind": {"type": "string", "default": "fact"},
                    "target_user": {"type": "string"},
                    "scope": {"type": "string", "enum": ["chat", "global"], "default": "chat"},
                    "slot_key": {"type": "string"},
                    "title": {"type": "string"},
                    "cues": {"type": "array", "items": {"type": "string"}},
                    "source_msg_id": {"type": "integer"},
                },
                "required": ["statement"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "memory_change",
            "description": "КОГДА: обновить свою память по ref ([M-id]/[O-id]/[P-id]): supersede (исправить), resolve_loop (закрыть обещание), merge (+merge_refs), archive (забыть), pin/unpin.",
            "parameters": {
                "type": "object",
                "properties": {
                    "ref": {"type": "string"},
                    "op": {"type": "string", "enum": ["pin", "unpin", "supersede", "archive", "resolve_loop", "merge"]},
                    "statement": {"type": "string"},
                    "merge_refs": {"type": "array", "items": {"type": "string"}},
                    "expected_version": {"type": "integer"},
                    "reason": {"type": "string"},
                },
                "required": ["ref", "op"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "reminders",
            "description": "КОГДА: напоминания UTC+5: schedule («через X / завтра в HH:MM»), list, cancel.",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["schedule", "list", "cancel"]},
                    "about": {"type": "string"},
                    "when": {"type": "string"},
                    "delay_minutes": {"type": "integer"},
                    "target_user": {"type": "string"},
                    "reminder_id": {"type": "integer"},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "chat_game",
            "description": "КОГДА: чат-игры и авторские шоу со счётом (danetki/spy/quiz/crop_guess/custom_show): start, action (hint/next_crop/award/next_question/finish), status, leaderboard.",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["start", "action", "status", "leaderboard"]},
                    "game_type": {"type": "string", "enum": ["danetki", "spy", "quiz", "crop_guess", "custom_show"]},
                    "topic": {"type": "string"},
                    "players": {"type": "array", "items": {"type": "string"}},
                    "move": {"type": "string", "enum": ["hint", "next_crop", "award", "next_question", "finish"]},
                    "user": {"type": "string"},
                    "points": {"type": "integer"},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "forget_me",
            "description": "КОГДА: участник просит «забудь меня / удали всё обо мне» — немедленно стирает факты о нём (scope='chat' или 'all' в ЛС).",
            "parameters": {
                "type": "object",
                "properties": {"scope": {"type": "string", "enum": ["chat", "all"], "default": "chat"}},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "propose_skill",
            "description": "КОГДА: сохранить удачный сложный скрипт из python_repl как черновик скилла на одобрение Owner.",
            "parameters": {
                "type": "object",
                "properties": {
                    "slug": {"type": "string"},
                    "title": {"type": "string"},
                    "description": {"type": "string"},
                    "code_recipe": {"type": "string"},
                },
                "required": ["slug", "title", "code_recipe"],
            },
        },
    },
    # ---- 6. WEB, PINTEREST & SMART LINK RESEARCH ----
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": "КОГДА: ВСЕГДА при любом незнакомом или изменчивом внешнем факте — НИКОГДА не гадай (новости, патчи, игры/аниме, версии; для курсов валют/крипты/погоды лучше live_quote!). Поддерживает queries=[...] (до 4 параллельных запросов за 1 вызов!).",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "queries": {"type": "array", "items": {"type": "string"}, "description": "До 4 параллельных поисковых запросов за 1 вызов (объединяет и дедуплицирует результаты)."},
                    "topic": {"type": "string", "enum": ["general", "news", "finance"]},
                    "time_range": {"type": "string", "enum": ["day", "week", "month", "year"]},
                    "max_results": {"type": "integer"},
                    "search_depth": {"type": "string", "enum": ["basic", "advanced"]},
                    "include_domains": {"type": "array", "items": {"type": "string"}},
                    "exclude_domains": {"type": "array", "items": {"type": "string"}},
                    "include_images": {"type": "boolean", "default": False},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web_extract",
            "description": "КОГДА: прочитать полный текст 1–5 страниц в markdown (первоисточник из web_search, текст песни, доки; обходит JS/Cloudflare).",
            "parameters": {
                "type": "object",
                "properties": {
                    "urls": {"type": "array", "items": {"type": "string"}},
                    "extract_depth": {"type": "string", "enum": ["basic", "advanced"]},
                },
                "required": ["urls"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web_crawl",
            "description": "КОГДА: обойти раздел сайта по ссылкам (до 8 стр.: доки/блог). Для 1–5 страниц лучше web_extract.",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string"},
                    "instructions": {"type": "string"},
                    "max_depth": {"type": "integer"},
                    "limit": {"type": "integer"},
                },
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web_map",
            "description": "КОГДА: быстро получить карту до 40 URL сайта, чтобы выбрать нужные для web_extract.",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string"},
                    "instructions": {"type": "string"},
                    "max_depth": {"type": "integer"},
                },
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web_image_search",
            "description": "КОГДА: найти канон-рефы на Fandom Wiki/Wiki.gg/Wikipedia (prefer_canon=true → инфобокс + галерея + описание) или веб-картинки/мемы. Поддерживает queries=[...] (до 5 персонажей/запросов за 1 вызов!).",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "queries": {"type": "array", "items": {"type": "string"}, "description": "До 5 параллельных запросов поиска картинок/канон-рефов за 1 вызов."},
                    "prefer_canon": {"type": "boolean", "default": False},
                    "max_results": {"type": "integer"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "pinterest",
            "description": "КОГДА: искать эстетику/арты/рефы (action='search') или читать доску/пин (action='board'). Отдаёт прямые i.pinimg.com URL.",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["search", "board"]},
                    "query": {"type": "string"},
                    "board_or_url": {"type": "string"},
                    "max_results": {"type": "integer", "default": 6},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web_inspect_image",
            "description": "КОГДА: глазами проверить 1 или сразу до 6 (urls=[...] -> 1 контакт-лист VLM!) веб-картинок через Vision перед артом или отправкой.",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string"},
                    "urls": {"type": "array", "items": {"type": "string"}, "description": "До 6 URL изображений — скачает параллельно и проверит контакт-листом за 1 Vision-вызов."},
                    "question": {"type": "string"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "send_web_image",
            "description": "КОГДА: отправить проверенную веб-картинку (url) или альбом 2–10 (urls=[...]); save_to_vault=true — в сейф.",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string"},
                    "urls": {"type": "array", "items": {"type": "string"}, "description": "Список 2..10 URL для отправки единым Telegram-альбомом."},
                    "caption": {"type": "string"},
                    "save_to_vault": {"type": "boolean", "default": False},
                    "title": {"type": "string"},
                    "tags": {"type": "string"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web_digest_link",
            "description": "КОГДА: разобрать ссылку YouTube/GitHub/PDF/статью («кратко о чём») → 5 тезисов + вердикт.",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string"},
                    "focus": {"type": "string"},
                },
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "fetch_url",
            "description": "КОГДА: прочитать 1 или сразу до 5 (urls=[...]) вики-страниц (*.fandom.com / *.wiki.gg / Wikipedia → текст + прямые URL портретов) или прямых URL за 1 вызов.",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string"},
                    "urls": {"type": "array", "items": {"type": "string"}, "description": "До 5 URL для параллельного чтения за 1 вызов."},
                },
                "required": [],
            },
        },
    },
    # ---- 7. v9.6 FUNDAMENTAL ORTHOGONAL PRIMITIVES ----
    {
        "type": "function",
        "function": {
            "name": "read_skill",
            "description": "КОГДА: сразу (без Docker) прочитать один или несколько плейбуков из `skills/*.md` (например `chat_multi_donut_activity`, `art_and_references`, `html_canvas_mini_game`, `chat_leader_race_gif`) и/или сигнатуры SDK песочницы (`include_api_help`). Работает во всех чатах!",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Имя скилла (пусто = список всех 20 скиллов)."},
                    "names": {"type": "array", "items": {"type": "string"}, "description": "Список имён скиллов за 1 вызов."},
                    "include_api_help": {"type": "array", "items": {"type": "string"}, "description": "Темы/методы SDK песочницы (напр. ['chat_sql', 'send_file', 'ocr_boxes'])."},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "inspect_attachment",
            "description": "КОГДА: быстро (~30мс, БЕЗ Docker!) прочитать прикреплённый в сообщении документ/файл чата: PDF, DOCX, XLSX, CSV/TSV, JSON/код/логи, список файлов ZIP/TAR или проверить заголовки APK/EXE. Работает даже без python_repl.",
            "parameters": {
                "type": "object",
                "properties": {
                    "message_id": {"type": "integer", "description": "#msg_id сообщения с документом (если не указан — берёт reply_to)."},
                    "max_chars": {"type": "integer", "default": 6000},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "style_consult",
            "description": (
                "КОГДА: подать найденное смешно/дерзко/живо, а не отчётом. Дай проверенные факты и черновик — режиссёр стиля вернёт 3 варианта; финал пишешь сам."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "facts": {"type": "string"},
                    "draft": {"type": "string"},
                    "goal": {"type": "string", "description": "рассмешить/поддеть"},
                    "intensity": {"type": "string", "enum": ["soft", "balanced", "sharp", "spicy"]},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "chat_sql",
            "description": (
                "КОГДА: произвольный быстрый аналитический SQL SELECT (~10мс!) по ЛОКАЛЬНОМУ кэшу БД текущего чата — таблица `chat_messages` "
                "(msg_id, ts, date_local, hour_local, sender_id, sender_name, sender_username, reply_to_msg_id, text, media_type, media_desc, is_bot, is_tg_bot, thread_id; "
                "word_count(text), char_len(text), lower(text)). Это кэш, не вся история: с date_from/period недостающее дозагрузится из Telegram (`coverage`)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "sql": {"type": "string", "description": "Только read-only SELECT / WITH SELECT по таблице `chat_messages`."},
                    "period": {"type": "string", "description": "today|yesterday|last_24h|last_3d|last_7d|last_30d"},
                    "date_from": {"type": "string", "description": "YYYY-MM-DD[ HH:MM]"},
                    "date_to": {"type": "string"},
                    "params": {"type": "array", "items": {"type": "string"}, "description": "Опциональные позиционные параметры `?`."},
                    "limit": {"type": "integer", "default": 100},
                },
                "required": ["sql"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "live_quote",
            "description": (
                "КОГДА: нужны точные живые курсы валют (USD/KZT, EUR/KZT, USD/RUB, EUR/USD), криптовалют (BTC/USD, ETH/USD, TON/USD, SOL/USD), "
                "история за N дней для графиков (history_days=7), живая погода по городу (weather_city) или точное время в IANA-таймзоне. "
                "Прямой API-оракул с меткой UTC (~180мс) — НИКОГДА не даёт устаревших цифр из старых статей!"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "symbols": {"type": "array", "items": {"type": "string"}, "description": "Список пар, напр. ['USD/KZT', 'EUR/KZT', 'BTC/USD']."},
                    "history_days": {"type": "integer", "default": 0, "description": "Опционально 2..30 дней истории для графиков/спарклайнов."},
                    "weather_city": {"type": "string", "description": "Город для прогноза погоды (напр. 'Алматы', 'Москва')."},
                    "timezone": {"type": "string", "description": "IANA-таймзона (напр. 'Asia/Almaty', 'Europe/Moscow', 'UTC')."},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "telegram_poll",
            "description": "КОГДА: создать нативный опрос/викторину (action='create'), ПРОГОЛОСОВАТЬ в существующем опросе чата (action='vote', message_id, vote_options), отменить голос (action='retract') или посмотреть активные опросы (action='list').",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["create", "vote", "retract", "list"], "default": "create"},
                    "message_id": {"type": "integer", "description": "ID сообщения с опросом (для vote/retract; если не задан — берётся опрос из реплая или последний активный)."},
                    "vote_options": {"type": "array", "items": {"type": ["integer", "string"]}, "description": "Для vote: текст/подстрока варианта (напр. ['Перплексити']) или 0-based индекс ([1])."},
                    "question": {"type": "string"},
                    "options": {"type": "array", "items": {"type": "string"}, "description": "Для create: 2..10 вариантов."},
                    "is_quiz": {"type": "boolean", "default": False},
                    "correct_option_id": {"type": "integer", "default": 0},
                    "explanation": {"type": "string"},
                    "is_anonymous": {"type": "boolean", "default": True},
                    "multiple_answers": {"type": "boolean", "default": False},
                },
                "required": [],
            },
        },
    },
]
