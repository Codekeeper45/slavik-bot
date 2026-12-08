"""Compact, byte-stable OpenAI tool schemas for Slavik Bot (53 tools, v11.4).

Re-exported by `slavik_bot.tools.TOOL_SCHEMAS` for full backwards compatibility.
Descriptions are kept crisp and cache-stable (<31.1k chars total) without dropping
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
                "КОГДА: графики/гифки, стата, PDF/Excel/Word, монтаж видео/аудио (`ffmpeg`, `read_skill('video_studio')`), OCR, код. "
                "Docker (1024МБ, 2 CPU, /workspace 250МБ, сеть=none; без `glob('/**')`). "
                "Отправка: `send_photo`/`send_video`/`send_file`/`send_album`/`send_voice`. "
                "SDK: `download_media`, `extract_frames`, `inspect_video`, `generate_art_to_file`, `tts_to_file`, `toster_archive_query`, `clean_plot_label`, `chat_*`, `web_*`, `help_api`."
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
            "description": "КОГДА: в истории виден сжатый хэндл 'res#N' и нужно дочитать полный вывод по offset/limit или найти строку по query.",
            "parameters": {
                "type": "object",
                "properties": {
                    "handle": {"type": "string"},
                    "offset": {"type": "integer", "default": 0},
                    "limit": {"type": "integer", "default": 4500},
                    "query": {"type": "string"},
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
                "КОГДА: ГС/войс, озвучка или песня (Fish Audio s3-pro-free; резерв Gemini TTS). "
                "Голос → voice_settings(action='search'); многоголосие speakers=[...]. Песня: найди текст через web_search. "
                "Теги: [chuckle], [laugh], [whisper], [sigh], [excited], [sad], [singing], [pause]."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string"},
                    "lyrics_query": {"type": "string"},
                    "voice_id": {"type": "string"},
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
            "description": "КОГДА: удалить СВОИ сообщения (last_n=N или msg_ids) или перенести свои фото, арты, альбомы и тексты в другой раздел форума: move_to_topic=id раздела копирует их туда и удаляет здесь.",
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
            "name": "chat_info",
            "description": (
                "КОГДА: список участников/админов чата (user_id, @username, упоминание [Имя](tg://user?id=ID) без ника), "
                "инфо о текущем или другом чате/группе (описание, число людей, закреп), профиль участника или список всех чатов/групп Славика."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["info", "members", "admins", "user", "my_chats"], "default": "info"},
                    "chat_query": {"type": "string", "description": "Название, @nick или chat_id другой группы (пусто = текущий чат)."},
                    "query": {"type": "string", "description": "Поиск по имени/@nick (members/my_chats) или цель для user."},
                    "limit": {"type": "integer", "default": 100},
                },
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
            "description": "КОГДА: прочитать переписку вокруг 1–6 #msg_id или всю цепочку ветки реплаев (mode='thread').",
            "parameters": {
                "type": "object",
                "properties": {
                    "message_id": {"type": "integer"},
                    "message_ids": {"type": "array", "items": {"type": "integer"}, "description": "До 6 #msg_id батчем."},
                    "mode": {"type": "string", "enum": ["window", "thread"], "default": "window"},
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
            "description": "КОГДА: глазами рассмотреть 1–6 (message_ids/media_ids → 1 контакт-лист VLM) фото, мемов, стикеров, графиков или видео/GIF (3 кадра; для полного видео лучше inspect_video) из чата, сейфа или `/workspace`.",
            "parameters": {
                "type": "object",
                "properties": {
                    "message_id": {"type": "integer"},
                    "message_ids": {"type": "array", "items": {"type": "integer"}},
                    "media_id": {"type": "integer"},
                    "media_ids": {"type": "array", "items": {"type": "integer"}},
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
            "name": "inspect_video",
            "description": "КОГДА: посмотреть видео/кружок/GIF/ссылку (YouTube/TikTok/X/IG) в динамике + услышать речь (stealth/tinsel-alpha + STT) из чата, сейфа, URL или `/workspace`.",
            "parameters": {
                "type": "object",
                "properties": {
                    "message_id": {"type": "integer"},
                    "url": {"type": "string"},
                    "file_path": {"type": "string"},
                    "media_id": {"type": "integer"},
                    "start_sec": {"type": "number"},
                    "end_sec": {"type": "number"},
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
            "description": "КОГДА: вспомнить факты, ситуации, портреты, лор, обещания, свои прошлые слова/шаги (lane='my_trace') или историю арта/правки (lane='artifact_history').",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "msg_id": {"type": "integer"},
                    "lane": {"type": "string", "enum": ["all", "facts", "situations", "portraits", "open_loops", "lessons", "lore", "my_trace", "artifact_history"]},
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
            "description": "КОГДА: ведущий чат-игр (clocktower «Башня», spy, danetki, quiz, crop_guess, custom_show): start, action, status, leaderboard. Для «Башни» читай read_skill('clocktower_snv').",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["start", "action", "status", "leaderboard"]},
                    "game_type": {"type": "string", "enum": ["danetki", "spy", "quiz", "crop_guess", "custom_show", "clocktower"]},
                    "topic": {"type": "string"},
                    "players": {"type": "array", "items": {"type": "string"}},
                    "move": {"type": "string"},
                    "user": {"type": "string"},
                    "target": {"type": "string"},
                    "role": {"type": "string"},
                    "points": {"type": "integer"},
                    "data": {"type": "object"},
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
            "description": "КОГДА: любой свежий/незнакомый факт — НИКОГДА не гадай (новости, соцсети platform='youtube'|'x'|'instagram'|'tiktok'|'reddit'|'github'; queries=[...] до 4). Курсы/погода → live_quote.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "queries": {"type": "array", "items": {"type": "string"}},
                    "platform": {"type": "string", "enum": ["web", "youtube", "x", "instagram", "tiktok", "reddit", "github"]},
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
            "description": "КОГДА: прочитать полный текст 1–5 страниц/постов (первоисточник, доки, посты X/Instagram/TikTok с фото; обходит JS/Cloudflare).",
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
            "description": "КОГДА: найти канон-рефы Wiki (prefer_canon=true), картинки в вебе или фото в X/Instagram/TikTok (source='x'|'instagram'|'tiktok'). Поддерживает queries=[...] (до 5).",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "queries": {"type": "array", "items": {"type": "string"}, "description": "До 5 запросов."},
                    "source": {"type": "string", "enum": ["all", "web", "x", "instagram", "tiktok"]},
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
                    "urls": {"type": "array", "items": {"type": "string"}, "description": "До 6 URL контакт-листом."},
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
                    "urls": {"type": "array", "items": {"type": "string"}, "description": "2..10 URL альбомом."},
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
            "description": "КОГДА: разобрать ссылку YouTube/GitHub/PDF/X/Instagram/TikTok/статью («кратко о чём») → тезисы + вердикт.",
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
            "description": "КОГДА: прочитать 1–5 (urls=[...]) постов X/Instagram/TikTok (текст+прямые фото), вики-страниц или прямых URL.",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string"},
                    "urls": {"type": "array", "items": {"type": "string"}, "description": "До 5 URL параллельно."},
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
            "description": "КОГДА: без Docker прочитать плейбуки `skills/*.md` (`video_studio`, `art_and_references`, `stream_moments` и др.) и/или SDK (`include_api_help`).",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "names": {"type": "array", "items": {"type": "string"}},
                    "include_api_help": {"type": "array", "items": {"type": "string"}},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "inspect_attachment",
            "description": "КОГДА: без Docker (~30мс) прочитать файл чата: PDF, DOCX, XLSX, CSV, JSON/код/логи, ZIP/TAR, заголовки APK/EXE.",
            "parameters": {
                "type": "object",
                "properties": {
                    "message_id": {"type": "integer"},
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
                "КОГДА: посоветоваться со вторым слоем (GLM) — что смело сделать по размытой просьбе или как подать ответ живо/дерзко. Передай goal и/или facts/draft."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "facts": {"type": "string"},
                    "draft": {"type": "string"},
                    "goal": {"type": "string", "description": "что сделать / цель подачи"},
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
                "КОГДА: быстрый SQL SELECT (~10мс) по кэшу чата `chat_messages` "
                "(msg_id, ts, date_local, hour_local, sender_id, sender_name, sender_username, reply_to_msg_id, text, media_type, media_desc, is_bot, is_tg_bot, thread_id; "
                "word_count/char_len/lower). С date_from/period пробелы дозагружаются из Telegram (`coverage`)."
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
            "description": "КОГДА: курсы валют (USD/KZT, USD/RUB), крипты (BTC/USD, TON/USD), история (history_days=7), погода (weather_city) или время в IANA-таймзоне (~180мс).",
            "parameters": {
                "type": "object",
                "properties": {
                    "symbols": {"type": "array", "items": {"type": "string"}},
                    "history_days": {"type": "integer", "default": 0},
                    "weather_city": {"type": "string"},
                    "timezone": {"type": "string"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "telegram_poll",
            "description": "КОГДА: опрос/викторина: create, vote (message_id, vote_options), retract или list.",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["create", "vote", "retract", "list"], "default": "create"},
                    "message_id": {"type": "integer"},
                    "vote_options": {"type": "array", "items": {"type": ["integer", "string"]}},
                    "question": {"type": "string"},
                    "options": {"type": "array", "items": {"type": "string"}},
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
    {
        "type": "function",
        "function": {
            "name": "video_director",
            "description": (
                "КОГДА: видеомонтаж, бит-эдит, клип в Kimo MCP, песенный мешап по словам или перевод/многоголосый дубляж видео "
                "(субагент на GPT 6.2 Sol сам подбирает исходники/голоса шоу, монтирует, проверяет видео глазами+ушами и отправляет). "
                "Ролик выдаёт всегда; без пометок «монтаж». Синтез в brief не запрещай без просьбы."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "brief": {"type": "string", "description": "ТЗ: стиль, персонажи, трек/песня, ссылки."},
                    "mode": {"type": "string", "enum": ["auto", "beat_edit", "mashup", "dub", "kimo_motion", "remix"], "default": "auto"},
                    "source_msg_ids": {"type": "array", "items": {"type": "integer"}},
                    "source_urls": {"type": "array", "items": {"type": "string"}},
                    "deliver": {"type": "boolean", "default": True},
                },
                "required": ["brief"],
            },
        },
    },
]
