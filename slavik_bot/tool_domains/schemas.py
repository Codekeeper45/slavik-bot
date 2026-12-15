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
                "КОГДА: графики/гифки, стата, PDF/Excel/Word, монтаж (`ffmpeg`, `read_skill('video_studio')`), стримы (`stream_moments`), OCR, код. "
                "Docker (1ГБ, 2CPU, /workspace 250МБ, без сети и `glob('/**')`). "
                "Отправка: `send_photo`/`send_video`/`send_file`/`send_album`/`send_voice`/`send_sticker_file`/`edit_my_message`. "
                "SDK: `download_media`, `extract_frames`, `inspect_video`, `media_*`, `generate_art_to_file`, `tts_to_file`, `toster_archive_query`, `clean_plot_label`, `chat_*`, `web_*`, `help_api`."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "code": {"type": "string", "description": "Python-код (объединяй шаги; кэшируй в /workspace)."},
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
                "КОГДА: арт/мем/стикер (as_sticker→512 WebP), до 6/ход (один альбом). "
                "Передавай рефы (канон героев — через find_chat_references/web_image_search), ref_notes, aspect_ratio; правка: edit_mode=true."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "prompt": {"type": "string"},
                    "exact_caption": {"type":"string", "maxLength":180, "description":"Дословная подпись на отдельной полосе под артом. Скопируй с оригинала, в prompt её не повторяй. Для текста внутри сцены используй prompt."},
                    "aspect_ratio": {"type": "string", "enum": ["1:1", "16:9", "9:16", "3:2", "2:3"]},
                    "as_sticker": {"type": "boolean"},
                    "sticker_emoji": {"type": "string"},
                    "amend_job_id": {"type": "string", "description": "Поправить активный заказ."},
                    "participant_names": {"type": "array", "items": {"type": "string"}, "description": "Авы участников: укажи КАЖДОГО (себя: «Славик»)."},
                    "include_sender_avatar": {"type": "boolean", "description": "Ава автора, не твоя."},
                    "ref_msg_ids": {"type": "array", "items": {"type": "integer"}},
                    "ref_media_ids": {"type": "array", "items": {"type": "integer"}, "description": "media_id сейфа."},
                    "ref_urls": {"type": "array", "items": {"type": "string"}},
                    "ref_notes": {"type": "string", "description": "По рефам: оригинал, последняя версия, что сохранить, область правки и чья это деталь, её положение на кадре. Кто на каком и что брать/править."},
                    "no_refs": {"type": "boolean"},
                    "edit_mode": {"type": "boolean"},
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
                    "include_sender_avatar": {"type": "boolean"},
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
                    "verify_canon": {"type": "boolean"},
                    "on_image_text": {"type": "string"},
                    "precision": {"type": "string", "enum": ["strict", "creative"], "default": "strict"},
                    "ref_type": {"type": "string", "enum": ["any", "canon", "fanart"], "default": "any"},
                    "sender": {"type": "string"},
                    "media_kind": {"type": "string", "enum": ["all", "sticker", "photo"], "default": "all"},
                    "pack_names": {"type": "array", "items": {"type": "string"}},
                    "topic_ids": {"type": "array", "items": {"type": "string"}},
                    "prefer_canon": {"type": "boolean"},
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
            "description": "КОГДА: найти голос в каталоге Fish Audio (action='search') или сменить постоянный голос чата (action='select', Embro/ЛС).",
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
            "description": "КОГДА: сейф. looks: внешность query или автора. learn_look: персонаж query, либо без query если автор представился в ответе на своё фото. Черты note, message_id фото. forget_look: message_id.",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["save_chat", "save_web", "list", "send", "fandom", "looks", "learn_look", "forget_look"]},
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
            "description": "КОГДА: стикер со всех паков/чата или GIF (kind='gif' — сохранённые или @gif). По doc_id или query/emoji/pack; live_search=true ищет в Telegram.",
            "parameters": {
                "type": "object",
                "properties": {
                    "kind": {"type": "string", "enum": ["sticker", "gif"], "default": "sticker"},
                    "doc_id": {"type": "integer"},
                    "query": {"type": "string"},
                    "emoji": {"type": "string"},
                    "pack": {"type": "string"},
                    "live_search": {"type": "boolean"},
                    "caption": {"type": "string"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "sticker_pack",
            "description": "КОГДА: инфо о паке Славика (info) или добавить #message_id в пак (add). Новые рисуй через generate_art.",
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
                "КОГДА: в начале/середине долгой задачи (≤160 симв., макс 1/3). "
                "НИКОГДА не вызывай перед финальным ответом."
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
            "description": "КОГДА: удалить СВОИ сообщения (last_n/msg_ids) или перенести свои фото/арты/альбомы в другой раздел форума (move_to_topic).",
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
            "description": "КОГДА: проверить лимит участника или бюджет чата.",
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
            "description": "КОГДА: Embro меняет ЧС, лимиты, настройки. quieter: админ/Embro просит реже вклиниваться.",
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
                    "include_service": {"type": "boolean"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "chat_search",
            "description": "КОГДА: поиск по всей истории чата до #1 (queries до 5, deep, sender, даты, min_chars длиннопосты, timeline карта по дням, topic_ids).",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "queries": {"type": "array", "items": {"type": "string"}},
                    "deep": {"type": "boolean"},
                    "reverse": {"type": "boolean"},
                    "before_id": {"type": "integer"},
                    "min_id": {"type": "integer"},
                    "sender": {"type": "string"},
                    "date_from": {"type": "string"},
                    "date_to": {"type": "string"},
                    "period": {"type": "string"},
                    "min_chars": {"type": "integer"},
                    "timeline": {"type": "boolean"},
                    "exact": {"type": "boolean"},
                    "regex": {"type": "boolean"},
                    "case_sensitive": {"type": "boolean"},
                    "media_filter": {"type": "string", "enum": ["all", "photo", "document", "voice", "video", "url", "pinned"]},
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
            "description": "КОГДА: рассмотреть/сравнить 1–6 фото, стикеров, графиков или видео/GIF (3 кадра) из чата, сейфа или /workspace. message_ids/media_ids → контакт-лист VLM.",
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
            "description": "КОГДА: посмотреть видео/кружок/GIF/ссылку (YouTube/TikTok/X/IG) в динамике + услышать речь (Muse Ember + STT) из чата, сейфа, URL или `/workspace`.",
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
                "КОГДА: локальная статистика чата (топ авторов, полуночники/жаворонки, пики часов, пары), профиль участника "
                "ИЛИ подсчёт terms. Кеш до 25k сообщ. (period='all' = локальный кеш, см. coverage)."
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
                    "include_bots": {"type": "boolean"},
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
            "description": "КОГДА: lane=research покажет исследования этого автора в теме за 48 ч. Также вспомнить факты, ситуации, портреты, лор, обещания, свои шаги (lane='my_trace'), историю арта (lane='artifact_history') или визуал/стикеры (lane='visual').",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "msg_id": {"type": "integer"},
                    "lane": {"type": "string", "enum": ["all", "facts", "situations", "portraits", "open_loops", "lessons", "lore", "visual", "my_trace", "artifact_history", "research"]},
                    "mode": {"type": "string", "enum": ["lite", "pro", "ultra"]},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "memory_open",
            "description": "КОГДА: История исследования по ref=R-id с offset. Можно раскрыть записи памяти (#id), находки рабочей тетради (F-id) или сдвиги опыта (E-id); refs до 6 за вызов.",
            "parameters": {
                "type": "object",
                "properties": {
                    "ref": {"type": "string"},
                    "offset": {"type": "integer", "minimum": 0},
                    "refs": {"type": "array", "items": {"type": "string"}},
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
            "description": "КОГДА: research_ref=R-id продолжает исследование и записывает statement (признаки, отвергнутые версии, причины и следующий шаг) только в него. Или тихо запомнить факт/портрет (family='portrait'+target_user), знание/термин/ассортимент темы чата (family='domain'+title+cues), сдвиг опыта (family='self_evolution') или визуал/стикер через refs (sticker:id, vault:id, art:mid, msg:mid). Без отчёта.",
            "parameters": {
                "type": "object",
                "properties": {
                    "statement": {"type": "string"},
                    "research_ref": {"type": "string", "pattern": "^R-[0-9]+$"},
                    "family": {"type": "string", "enum": ["atomic", "situation", "culture", "experience", "portrait", "self_evolution", "domain"], "default": "atomic"},
                    "kind": {"type": "string", "default": "fact", "description": "fact для события, opinion для мнения, joke для шутки, hypothesis для версии. Укажи source_msg_id. Исправление через memory_change supersede."},
                    "target_user": {"type": "string"},
                    "scope": {"type": "string", "enum": ["chat", "global"], "default": "chat"},
                    "slot_key": {"type": "string"},
                    "title": {"type": "string"},
                    "cues": {"type": "array", "items": {"type": "string"}},
                    "refs": {"type": "array", "items": {"type": "string"}},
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
            "description": "КОГДА: обновить память по ref ([M-id]/[O-id]/[P-id]/[E-id]/self_note_*): supersede, resolve_loop, merge, archive, pin/unpin.",
            "parameters": {
                "type": "object",
                "properties": {
                    "ref": {"type": "string"},
                    "op": {"type": "string", "enum": ["pin", "unpin", "supersede", "archive", "resolve_loop", "merge"]},
                    "statement": {"type": "string"},
                    "refs": {"type": "array", "items": {"type": "string"}},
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
            "description": "КОГДА: чат-игры (clocktower → read_skill('clocktower_snv'), spy, danetki, quiz, crop_guess, custom_show) и TG-эмодзи action='dice' (topic='🎲|🎯|🏀|⚽|🎳|🎰').",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["start", "action", "status", "leaderboard", "dice"]},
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
            "description": "КОГДА: сохранить удачный сложный скрипт из python_repl как черновик скилла на одобрение Embro.",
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
                    "include_images": {"type": "boolean"},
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
                    "prefer_canon": {"type": "boolean"},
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
                    "save_to_vault": {"type": "boolean"},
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
            "description": "КОГДА: без Docker прочитать `skills/*.md` (`video_studio`, `art_and_references`, `chat_games_and_polls`, `stream_moments` и др.) и SDK (`include_api_help`).",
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
                "mode=edit по желанию после инструментов: передай draft и факты, GLM Flash вернёт keep или rewrite. Решение и отправка за тобой. mode=advice: посоветоваться с GLM 5.4 — додумать по контексту/подтексту вместо «подтверждения нет», выбрать смелый ход или живую подачу. Передай goal и facts/draft."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "mode": {"type": "string", "enum": ["advice","edit"]},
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
                    "sql": {"type": "string", "description": "Read-only SELECT/WITH по `chat_messages`."},
                    "period": {"type": "string", "description": "today|yesterday|last_24h|last_3d|last_7d|last_30d"},
                    "date_from": {"type": "string", "description": "YYYY-MM-DD[ HH:MM]"},
                    "date_to": {"type": "string"},
                    "params": {"type": "array", "items": {"type": "string"}, "description": "Позиционные `?`."},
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
            "description": "КОГДА: курсы USD/KZT, BTC/USD, металлы XPT/XPD/XAU/XAG (унция, грамм), history_days, погода weather_city, время timezone.",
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
                    "is_quiz": {"type": "boolean"},
                    "correct_option_id": {"type": "integer", "default": 0},
                    "explanation": {"type": "string"},
                    "is_anonymous": {"type": "boolean", "default": True},
                    "multiple_answers": {"type": "boolean"},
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
                "КОГДА: видеомонтаж, бит-эдит, клип в Kimo MCP, мешап (простой: toster_archive mashup) или перевод/дубляж видео "
                "(субагент GPT 6.2 Sol сам подбирает исходники/голоса шоу, монтирует, проверяет глазами+ушами, отправляет). "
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
