"""Read-only search over the Toster Script show archive (toster-archive service, data/toster.db).

The archive holds YouTube auto-subtitles of every show video, split into utterances and signed with the speaking
character (read from the speech bubble over the speaker; lines without a bubble belong to the host Toster).
Search is hybrid: SQLite FTS5 over utterances (words, Russian prefixes) + cosine over gemini-embedding-2 vectors of
~45 s passages, fused with reciprocal rank. Filters: speaker, video (title words or id), upload date range; results
can be ordered by relevance or chronologically ("когда впервые…"). `schema` explains the base and `sql` runs read-only
analytic SELECTs over it (SQLite authorizer: only SELECT/READ/FUNCTION, ro URI, query_only, timeout, row cap).
The archive is the fan base of the TosterScript show and is offered only in the chats listed in
`Settings.toster_archive_chats` (Тостер Скрипт chat and Светомафия, Embro 07.12) and only when the archive file exists.
"""
from __future__ import annotations

import asyncio
import bisect
import functools
from contextlib import closing
import json
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Optional

import numpy as np

from .archive_games import attach

TOOL_NAME = "toster_archive"

TOOL_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": TOOL_NAME,
        "description": (
            "КОГДА: вопросы про шоу ТостерСкрипт (Мафия с нейросетями, таверна, сказки и др.): кто что сказал, в каком "
            "видео, когда, сколько раз, кто чаще. База фандома: субтитры всех видео канала с подписью говорящего "
            "персонажа; не память чата и не сведения о людях из чата. "
            "compare: ищи закономерности и исключения среди персонажей. Сводка по ВСЕМ игрокам, пары и число совместных игр за мафию, роли, победы, первые реплики. "
            "players — сравниваемая группа, включая все варианты исключения. Остальные игроки тоже видны для проверки. Период по date_from/date_to или video. В video фраза в «кавычках» ищется дословно в названии. Источники по страницам. "
            "Если персонажи показаны картинкой без имён — полный каталог колобков чата доступен за 1 вызов media_vault(action='looks', query='*'). "
            "Для массовой проверки нескольких гипотез по базе игр за один шаг используй python_repl с api.toster_archive_query(action='compare'|'games'|'sql', ...). "
            "games: справка по всем партиям мафии: кто дон, мафия, шериф, кто победил, ничьи, число выставленных за день и ключевые события партии (notes с таймкодами, если партий ≤50) (speaker — игрок, role, winner, tie, nominated_min, video, даты), "
            "со ссылками и процентом побед; для долей ролей используй role_table (все участия, пропуски, диапазон), чёрные = дон + мафия + маньяк, если автор так задал; с неё начинай вопросы о ролях, победах, «лучший игрок», «список игр», «как победил»; "
            "scan: каждая стенограмма целиком читается ради одного вопроса (query — вопрос полным предложением, queries — "
            "другие формулировки; сузить video/датами). Минуты, расход квоты Go — для структурированных ролей/игр/исходов быстрее и дешевле compare/games/sql/search; "
            "если state='running', повторный scan с теми же query и queries без offset вернёт продолжение; "
            "pending: новые видео до индексации. С query точная фраза, с video вся стенограмма по страницам, авторство не установлено. "
            "related: поиск похожих фрагментов по готовому примеру video и t без сетевой модели, даже на лимите; "
            "похожие фрагменты — наводки. Пересказ прошлой игры не образует новую партию. "
            "events: найди эпизоды по нескольким queries (фразы или префиксы), сверяй соседние реплики и продолжай с next_offset. "
            "Совпадения слов могут относиться к одному событию. Для частот слов по всему архиву есть word_counts (см. schema). Реплики с именем могут быть обращением, донатом или пересказом. Самопредставления проверяй по тексту и соседям. "
            "find: автосубтитры, exact_occurrences дословно, total_occurrences с вариантами и частичными, speaker_dictionary для поиска ослышек (+speaker): ищет и искажённые субтитрами написания "
            "(формы, опечатки, похожее звучание, склейки), отдаёт полный счёт по персонажам и видео, все формы с числом "
            "(ложные вычти), строки страницами (offset) и by_meaning — пересказы по смыслу; для «найди все», «сколько раз» "
            "бери find, не search/sql; "
            "search: кандидаты по смыслу: векторы по всем формулировкам, потом ИИ проверяет кандидатов пачками, охват смотри в checked "
            "(10–40 с). Отдаёт сразу ВСЕ найденные моменты: found_total, results (по видео: цитата и ссылка каждого момента), partial "
            "(частичные и косвенные ответы с цитатами: реши сам, какие засчитать) и checked. Если пользователь вспоминает момент по описанию "
            "и подходит несколько выпусков/кандидатов — проверь и перечисли ВСЕ реально подходящие варианты со ссылками, не своди ответ к одному; "
            "query и/или до 6 формулировок в queries (+speaker, video, date_from/date_to; order oldest/newest — "
            "быстрый список по датам без проверки); all_words_by_speaker — все говорящие со всеми словами запроса; "
            "videos: список видео, games_count, order=alpha по алфавиту; read: стенограмма с секунды t; words: точные таймкоды слов у speaker для нарезки; "
            "schema: как устроена база, таблицы и примеры SQL (вызови перед первым sql); "
            "sql: аналитический SELECT по базе, только чтение; "
            "mashup: готовый видеомешап «персонаж говорит текст» из реплик шоу (lines=[{speaker,text}] или query+speaker; "
            "имена адресатов включай прямо в речь в именительном: «Ася Куран, я тебя люблю»; сначала целые фразы, потом слова, "
            "недостающее — только верифицированным голосом персонажа), ~1-2 мин, сам отправляет ролик; правки — python_repl по "
            "файлам из ответа или video_director. Факт из архива подтверждай ссылкой link (YouTube с таймкодом момента). "
            "Долгий scan/mashup или большой разбор можешь делегировать в фон через background_task(action='start'), чтобы не тормозить чат."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "queries": {"type": "array", "items": {"type": "string"}, "maxItems": 8,
                            "description": "разные формулировки одного вопроса: search, find, scan, events"},
                "players": {"type": "array", "items": {"type": "string"}, "description": "compare: точные имена группы, без объединения разных персонажей"},
                "role": {"type": "string", "enum": ["дон", "мафия", "шериф", "доктор", "маньяк", "мирный"], "description": "для games: точная роль (для всей команды города бери team='город')"},
                "team": {"type": "string", "enum": ["город", "мафия", "маньяк"], "description": "для games: команда игрока (город=мирный+шериф+доктор, мафия=мафия+дон)"},
                "player_won": {"type": "boolean", "description": "для games: индивидуальный исход игрока (true=победил, false=проиграл)"},
                "survived": {"type": "boolean", "description": "для games: выжил ли игрок до конца партии (true=не выбывал)"},
                "tie": {"type": "boolean", "description": "для games: только партии с ничьей в голосовании"},
                "nominated_min": {"type": "integer", "description": "для games: в один день выставили не меньше N игроков"},
                "winner": {"type": "string", "enum": ["мафия", "мирные", "маньяк", "ничья", "неизвестно"], "description": "для games"},
                "action": {"type": "string", "enum": ["compare", "games", "scan", "pending", "related", "events", "find", "search", "videos", "read", "schema", "sql", "words", "mashup"]},
                "offset": {"type": "integer", "description": "для search, find, compare, games, scan, events: откуда показывать дальше"},
                "individual": {"type":"boolean","description":"search: каждое попадание отдельно без склейки соседних 45 секунд"},
                "exact_only": {"type": "boolean", "description": "для find: только точные формы, без опечаток"},
                "lines": {"type": "array", "items": {"type": "object", "properties": {
                    "speaker": {"type": "string"}, "text": {"type": "string"}}},
                    "description": "для mashup: реплики по порядку"},
                "deliver": {"type": "boolean", "description": "для mashup: отправить видео сразу (default true)"},
                "caption": {"type": "string", "description": "для mashup: короткая подпись к ролику"},
                "vertical": {"type": "boolean", "description": "для mashup: вертикально 720x1280"},
                "fresh": {"type": "boolean", "description": "для mashup: «другие моменты» — не те вырезки, что в прошлый раз"},
                "use_tts": {"type": "boolean", "description": "для mashup: доозвучивать отсутствующие в архиве слова голосом персонажа (default true; false — только живые вырезки из шоу)"},
                "meaning": {"type": "boolean", "description": "для find: добавить by_meaning (default true)"},
                "query": {"type": "string", "description": "что искать (фраза, тема, событие). В games и videos текст не фильтрует выдачу. Для названий есть video, для периода date_from и date_to"},
                "speaker": {"type": "string", "description": "персонаж: Гемини, Клод, Тостер…"},
                "video": {"type": "string", "description": "слова из названия или id"},
                "date_from": {"type": "string", "description": "YYYY, YYYY-MM или YYYY-MM-DD"},
                "date_to": {"type": "string"},
                "order": {"type": "string", "enum": ["relevance", "oldest", "newest", "alpha"]},
                "t": {"type": "string", "description": "для read: секунда или мм:сс"},
                "sql": {"type": "string", "description": "для sql: один SELECT или WITH … SELECT (SQLite)"},
                "params": {"type": "array", "items": {"type": "string"}, "description": "для sql: значения для ?"},
                "limit": {"type": "integer"},
            },
        },
    },
}

RRF_K = 60.0
SEARCH_POOL = 60         # candidates of one wording (order=oldest/newest)
SEARCH_SHOW = 40
# Full collection (Embro 20.12: «на каждый вопрос 100 % информации, одним сканом по эмбеддингам + реранк»): every
# wording is scored against every passage of the archive at once, the candidates go to the decision model in bands
# in order of closeness, and the digging goes on while a band still holds something relevant.
COLLECT_POOL = 800       # baseline candidates per wording (single-wording queries expand up to 1500)
COLLECT_BAND = 100       # passages judged per step (10 decision calls at once)
COLLECT_ANSWER_CHARS = 115000  # Embro 20.12: generous budget so ALL matching candidates + readable quotes reach the model
COLLECT_MAX = 3000       # judged in total, at most (M1 20.12: answers sat as deep as 874 and 1154)
COLLECT_EMPTY_STOP = 3   # stop after 3 straight 0+0 bands once >=300 checked (saves quota without cutting recall)
COLLECT_SEC = 150.0      # judging stops after this long, the rest is reported as not checked
COLLECT_TEXT = 1500      # the judge reads the whole passage (16 % are longer than the 650 shown)
COLLECT_REL = 0.5        # decision probability from which a place is an answer
COLLECT_MAYBE = 0.25     # below the answer, still named as «может быть»
COLLECT_MERGE_SEC = 45.0 # found places of one video closer than this are one moment
SQL_MAX_ROWS = 1000
SQL_MAX_CELL = 600
SQL_MAX_CHARS = 95000
SQL_COUNT_CAP = 2000     # rows counted past the shown ones, so a partial list is never taken for all
_TOKEN_RE = re.compile(r"[0-9a-zа-яё]+", re.I)


_LAT_TRANS = str.maketrans({
    "a": "а", "b": "б", "c": "к", "d": "д", "e": "е", "f": "ф", "g": "г", "h": "х", "i": "и",
    "j": "дж", "k": "к", "l": "л", "m": "м", "n": "н", "o": "о", "p": "п", "q": "к", "r": "р",
    "s": "с", "t": "т", "u": "у", "v": "в", "w": "в", "x": "кс", "y": "й", "z": "з",
})
_SPEAKER_ALIASES: dict[str, str] = {
    "кхатгпт": "чатгпт", "гпт": "чатгпт", "чатгпт": "чатгпт",
    "клауде": "клод", "клод": "клод", "опус": "клодопус", "клодопус": "клодопус",
    "гемини": "гемини", "гимини": "гемини", "джемини": "гемини",
    "гемма": "гемма", "джемма": "гемма",
    "деепсеек": "дипсик", "дипсик": "дипсик",
    "мистрал": "мистраль", "мистраль": "мистраль",
    "квен": "квен", "квэн": "квен",
    "грок": "грок",
    "фласх": "флэш", "флеш": "флэш", "флэш": "флэш", "флош": "флэш",
    "геминифлэш": "флэш", "геминифлеш": "флэш", "гиминифлэш": "флэш", "джеминифлэш": "флэш",
    "фабле": "фэйбл", "фейбл": "фэйбл", "фэйбл": "фэйбл",
    "гигакхат": "гигачат", "гигачат": "гигачат",
    "минимакс": "минимакс", "кими": "кими", "кодекс": "кодекс", "мимо": "мимо",
    "зэя": "зая", "зея": "зая", "зая": "зая",
    "хаику": "хайку", "хайку": "хайку", "алиса": "алиса",
    "перплексити": "перплексити", "яндексгпт": "яндексгпт",
    "тостергпт": "тостергпт", "чаттвича": "чаттвича", "тостер": "тостер",
}



PHRASE_MAX = 6          # longest run of words looked up as one clip in phrases()
WORDS_UTT_CAP = 160      # lines heard per word in words(): enough for 5-12 good clips

def _norm(s: str) -> str:
    return (s or "").lower().replace("ё", "е")


def _in_unopened_quote_spillover(text: str, needle: str) -> bool:
    """True when `needle` appears BEFORE an unmatched closing quote (e.g. a donation letter ending with `\"`
    that spilled into the start of the next character's utterance in toster.db, 08.12 #763723)."""
    low = _norm(text)
    pos = low.find(_norm(needle))
    if pos < 0:
        return False
    before = low[:pos]
    after = low[pos:]
    if '"' in after and before.count('"') % 2 == 0:
        q_pos = after.find('"')
        # Unmatched closing quote: no opening quote before `needle`, and only one closing quote nearby after it
        if '"' not in before and after.count('"') % 2 == 1 and q_pos < 160:
            return True
    return False


def _speaker_key(s: str) -> str:
    k = re.sub(r"[^а-я0-9]", "", _norm(s).translate(_LAT_TRANS))
    return _SPEAKER_ALIASES.get(k, k)


def _stem(tok: str) -> str:
    """Prefix used for Russian word forms: «мафией» -> «мафи», «голосование» -> «голосован»."""
    return tok if len(tok) <= 4 else tok[: max(4, len(tok) - 2)]


def _date_bound(s: str, upper: bool) -> str:
    d = re.sub(r"[^0-9]", "", s or "")
    if len(d) == 4:
        return d + ("1231" if upper else "0101")
    if len(d) == 6:
        return d + ("31" if upper else "01")
    return d[:8] if len(d) >= 8 else ""


def _clock(sec: float) -> str:
    s = int(max(0, sec))
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


def _parse_t(s: Any) -> float:
    txt = str(s or "").strip().replace(",", ".")
    if not txt:
        return 0.0
    if re.fullmatch(r"\d+(?:\.\d+)?", txt):
        return max(0.0, float(txt))
    # Support mm:ss, hh:mm:ss, mm:ss.ms
    if ":" in txt:
        raw_parts = [p.strip() for p in txt.split(":") if p.strip() != ""]
        if raw_parts and all(re.fullmatch(r"\d+(?:\.\d+)?", p) for p in raw_parts[-3:]):
            val = 0.0
            for p in raw_parts[-3:]:
                val = val * 60.0 + float(p)
            return max(0.0, val)
    m = re.search(r"\d+(?:\.\d+)?", txt)
    return max(0.0, float(m.group(0))) if m else 0.0


def _link(video_id: str, sec: float) -> str:
    return f"https://youtu.be/{video_id}?t={int(max(0, sec))}"


def _date_h(d: str) -> str:
    return f"{d[6:8]}.{d[4:6]}.{d[:4]}" if len(d) == 8 else d


SCHEMA_GUIDE = """\
БАЗА ФАНДОМА ТОСТЕРСКРИПТ (SQLite, только чтение). Канал @TosterScriptTwo: субтитры YouTube всех видео шоу, разрезанные
на реплики и подписанные говорящим персонажем. Говорящего видно по облаку с репликой: хвост облака указывает на
персонажа, имя читается с таблички под ним; без облака говорит ведущий Тостер. Стыки реплик сверены по голосу.
Точность подписи по сверке с эталоном ~99% слов; ошибки бывают на стыках и в сценах без табличек.

ТАБЛИЦЫ (время везде в секундах от начала видео):
• videos(video_id, title, upload_date 'YYYYMMDD', duration_sec, channel_pos, stage, fmt, roster_json, n_utterances)
  stage='done' — видео в архиве; fmt='bubbles' — шоу с облаками, 'no_bubbles' — говорит только ведущий;
  channel_pos 0 = самое новое; roster_json — JSON-список персонажей, говоривших облаками.
• utterances(id, video_id, start, end, speaker, source, confidence, text) — реплика одного говорящего.
  speaker: имя персонажа как на табличке; 'Тостер' — ведущий; 'Письмо доната' — текст доната, который зачитывает
  ведущий; 'Неизвестный' — облако есть, имя не прочитано.
  source — на чём держится подпись: 'bubble' — облако над говорящим (надёжно); 'bubble_turn' — край реплики у облака;
  'voice_edge' — стык уточнён по голосу; 'voice' — живой гость без облака, найден по голосу (Аки);
  'host_no_bubble' — облака нет, приписано ведущему (вывод, а не наблюдение); 'unknown' — не прочитано.
• utterances_fts — полнотекстовый индекс FTS5 по utterances(text; speaker, video_id, utt_id без индекса).
  Поиск слов: WHERE utterances_fts MATCH 'мафи*' (звёздочка — все формы слова; фразы в "кавычках"; OR, NOT, NEAR).
  Связь с репликой: JOIN utterances u ON u.id = utterances_fts.utt_id.
• passages(id, video_id, start, end, speakers, text, vec) — куски ~45 с для поиска по смыслу. vec — вектор, в SQL
  не читается: поиск по смыслу делай через action=search.
• bubbles(id, video_id, start, end, speaker, source, tail_x, tail_y) — каждое найденное облако. source: 'vision' —
  имя прочитано, 'vision3'/'vision_seat' — со второго взгляда, 'vision_nobubble' — не облако, 'vision_unread' — не
  прочитано. Считать «сколько раз персонаж говорил облаком» удобно здесь (speaker не пустой).
• characters(name, status, first_video, videos, bubbles) — учёт персонажей: videos — в скольких видео говорил,
  bubbles — облаков, first_video — id самого раннего видео. first_seen — время пересчёта учёта, НЕ дата шоу.
• words(video_id, idx, start, end, text) — отдельные слова субтитров (1,5 млн строк, фильтруй по video_id).
• СПРАВКА ПО ПАРТИЯМ (в одном видео бывает несколько партий; готовые ответы даёт action=games):
  Границы сезона задаёт состав выпусков, дата загрузки может пересекаться с другими сезонами.
  Для проверки «только эти игроки» сравни весь состав, включая нулевые результаты. После JOIN по дням
  число партий = COUNT(DISTINCT game_id). Контроль выборки: SELECT v.title,g.video_id,
  COUNT(DISTINCT g.game_id),GROUP_CONCAT(DISTINCT p.player) FROM games g JOIN videos v USING(video_id)
  LEFT JOIN game_players p ON p.game_id=g.game_id GROUP BY g.video_id;
  games(game_id, video_id, n, start, end, setting, winner 'мафия|мирные|маньяк|ничья|неизвестно', win_t, players_n, days_n,
  ties_n — дней с ничьей в голосовании, check_note — что не сошлось);
  game_players(game_id, video_id, player, role 'дон|мафия|шериф|доктор|маньяк|мирный', side, won 0/1, basis, sure 0/1, start, quote,
  out_how 'голосование|ночь', out_day, out_t); game_days(game_id, video_id, day, start, nominated — кого выставили, nominated_n,
  voted_out, tie 0/1); game_nights(game_id, video_id, night, start, killed, don_check, sheriff_check, healed);
  game_notes(game_id, video_id, start, what) — яркие и нелепые события партий; games_read(video_id, kind, games) — что прочитано.
  Составлено моделью по субтитрам: sure=0 и check_note проверяй через read.
• Служебные (для анализа не нужны): voice_turns, voice_edges, voice_done, names, roster_frames, budget, meta.

ПЕРСОНАЖИ. Нейросети: Гемини, Гемма, Флэш, Клод Опус, Хайку, Фэйбл, ЧатГПТ, Кодекс, Астра, ЯндексГПТ, Алиса, Мистраль,
Девстраль, Пикстраль, Гигачат, Грок, Дипсик, Квен, Минимакс, Зая, Перплексити, Кими, Мимо, Солар; Анон (на своём шоу
подписан «Маска»); Чат Твича; ТостерГПТ; гости Аки, Йоха. На старых табличках Клод Опус подписан просто «Клод» —
спрашивают про Клода, учитывай обе подписи. Тени — ОТДЕЛЬНЫЕ персонажи в капюшонах, имя оригинала задом наперёд:
Долк, Инимег, Корг, Невк, Ьлартсим, Ьлартсведа, Итискелпреп, ТачаГиг, ТпгскеДНЯ, ТпгТАЧ, Тач Ачивта, Глэм.
Списка в базе нет — нет и персонажа; точный список: SELECT name, videos, bubbles FROM characters.

КАК ОТВЕЧАТЬ:
• роли, победы, список игр, статистика игроков — action=games, сложные срезы — sql по таблицам games*.
• «найди все случаи», сложный вопрос по смыслу, search ничего не дал — action=scan: он читает весь архив.
• «кто что сказал / где было / найди момент» — action=search (гибрид смысла и слов), потом read для контекста.
• «кто говорил такую фразу / кто так себя называл» — ответ «все, кто», а не первый найденный: проверь все совпадения
  sql-запросом по utterances_fts MATCH '"фраза"' (GROUP BY speaker) и назови каждого со ссылкой на момент.
• «сколько / кто чаще / в скольких видео / когда впервые / по месяцам» — action=sql, называй период и охват.
• НИКИ ЗРИТЕЛЕЙ И РЕДКИЕ ИМЕНА: субтитры YouTube их коверкают и склоняют («Рия Блеск» → «Рии Блеск», «реблеск»;
  «Хризоблеск» → «Хлизоблеск», «Кризоблеск», «Хризоблес»). Ищи по устойчивому куску и сразу по нескольким:
  WHERE text LIKE '%блеск%' OR text LIKE '%хризо%' (LIKE и lower() здесь без учёта регистра и ё), просмотри найденное
  глазами и отбрось чужое («блеск золота»). «0 упоминаний» говори только после такого поиска и action=search по
  смыслу; в подсчётах пиши «не меньше N» и перечисли найденные варианты написания со ссылками.
• Цитаты ведущего с source='host_no_bubble' — вывод; если важно, кто именно сказал, проверь read.
• ИСТОЧНИК В ОТВЕТЕ: каждый факт из архива подкрепляй ссылкой на YouTube с таймкодом момента, откуда он взят
  (search даёт link у каждого результата; read — t= у каждой строки и link_template; в sql выбери video_id и start —
  к строке добавится link). Для подсчётов дай ссылку хотя бы на пару характерных моментов и назови период и охват.

ПРИМЕРЫ SQL:
-- партии, где в один день выставили пятерых и больше
SELECT d.video_id, d.start, g.n, d.day, d.nominated FROM game_days d JOIN games g USING(game_id) WHERE d.nominated_n >= 5;
-- напарники по мафии и их победы
SELECT a.player, b.player, COUNT(*) AS games, SUM(a.won) AS wins FROM game_players a JOIN game_players b ON a.game_id=b.game_id
 AND a.player < b.player WHERE a.side='мафия' AND b.side='мафия' GROUP BY 1,2 ORDER BY games DESC;
-- кто из персонажей говорит больше всего (реплики и минуты)
SELECT speaker, COUNT(*) AS lines, ROUND(SUM(end-start)/60.0,1) AS minutes FROM utterances
 WHERE speaker NOT IN ('Тостер','Письмо доната','Неизвестный') GROUP BY speaker ORDER BY lines DESC LIMIT 15;
-- в скольких видео и когда впервые появился каждый персонаж
SELECT u.speaker, COUNT(DISTINCT u.video_id) AS videos, MIN(v.upload_date) AS first_date FROM utterances u
 JOIN videos v USING(video_id) WHERE u.source IN ('bubble','voice') GROUP BY u.speaker ORDER BY videos DESC;
-- кто чаще всех говорит слово «мафия»
SELECT u.speaker, COUNT(*) AS n FROM utterances_fts f JOIN utterances u ON u.id = f.utt_id
 WHERE utterances_fts MATCH 'мафи*' GROUP BY u.speaker ORDER BY n DESC LIMIT 10;
-- видео по месяцам
SELECT substr(upload_date,1,6) AS month, COUNT(*) AS videos, ROUND(SUM(duration_sec)/3600.0,1) AS hours
 FROM videos GROUP BY month ORDER BY month;
"""


def _fold(s: str) -> str:
    return s.casefold().replace("ё", "е")


@functools.lru_cache(maxsize=256)
def _like_re(pattern: str, escape: str) -> "re.Pattern[str]":
    out, i = [], 0
    while i < len(pattern):
        ch = pattern[i]
        if escape and ch == escape and i + 1 < len(pattern):
            out.append(re.escape(pattern[i + 1])); i += 2; continue
        out.append(".*" if ch == "%" else "." if ch == "_" else re.escape(ch)); i += 1
    return re.compile("".join(out), re.S)


def _sql_like(pattern: Any, value: Any, escape: Any = "") -> Optional[int]:
    """LIKE that ignores case for every alphabet (SQLite's own does it for ASCII only, so 'Рия' NOT LIKE '%рия%')
    and treats ё as е."""
    if pattern is None or value is None:
        return None
    pat, val = _fold(str(pattern)), _fold(str(value))
    if not escape and "_" not in pat:
        # Linear substring matching for the common LIKE '%word%' and prefix/suffix filters.
        pieces = pat.split("%")
        if len(pieces)==1:
            return int(pat==val)
        if not val.startswith(pieces[0]) or not val.endswith(pieces[-1]):
            return 0
        pos,end = len(pieces[0]), len(val)-len(pieces[-1])
        for piece in pieces[1:-1]:
            if piece:
                pos = val.find(piece,pos,end)
                if pos<0:
                    return 0
                pos += len(piece)
        return int(pos<=end)
    return int(_like_re(pat, str(escape or "")).fullmatch(val) is not None)


def _unicode_case(conn: sqlite3.Connection) -> None:
    """Replace SQLite's ASCII-only lower/upper/LIKE with Unicode ones on this connection."""
    conn.create_function("lower", 1, lambda v: v.lower() if isinstance(v, str) else v, deterministic=True)
    conn.create_function("upper", 1, lambda v: v.upper() if isinstance(v, str) else v, deterministic=True)
    conn.create_function("like", 2, _sql_like, deterministic=True)
    conn.create_function("like", 3, _sql_like, deterministic=True)


class TosterArchive:
    """One instance per db path; holds the passage-vector matrix in memory and reloads it when the archive grows."""

    _instances: dict[str, "TosterArchive"] = {}

    def __init__(self, path: str) -> None:
        self.path = str(path)
        self._lock = threading.RLock()
        self._vec_key: tuple[int, int, int, int] = (-1, -1, -1, -1)
        self._p_ids = np.zeros(0, dtype=np.int64)
        self._p_meta: list[tuple[str, float, float, str]] = []
        self._p_mat = np.zeros((0, 0), dtype=np.float32)

    @classmethod
    def get(cls, path: str) -> "TosterArchive":
        inst = cls._instances.get(str(path))
        if inst is None:
            inst = cls._instances[str(path)] = cls(path)
        return inst

    def available(self) -> bool:
        return bool(self.path) and Path(self.path).is_file()

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, timeout=15.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        attach(conn, self.path)      # games, game_players, … beside the archive tables when the index is built
        return conn

    # ---- shared pieces ----
    @staticmethod
    def _videos(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
        rows = conn.execute(
            "SELECT video_id, title, upload_date, duration_sec, stage, fmt, roster_json, n_utterances FROM videos"
        ).fetchall()
        vids = {r["video_id"]: dict(r) for r in rows}
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='video_titles'").fetchone():
            for vid, title in conn.execute("SELECT video_id,title FROM video_titles"):
                if vid in vids and title != vids[vid]["title"]:
                    vids[vid].setdefault("aliases", []).append(title)
        return vids

    @staticmethod
    def _coverage(vids: dict[str, dict[str, Any]]) -> dict[str, Any]:
        done = sum(1 for v in vids.values() if v["stage"] == "done")
        cov: dict[str, Any] = {"videos_in_archive": done, "videos_known": len(vids)}
        if done < len(vids):
            cov["note"] = "архив ещё наполняется: нет в результатах ≠ не было в шоу"
        return cov

    @staticmethod
    def _filter_videos(vids: dict[str, dict[str, Any]], video: str, date_from: str, date_to: str) -> list[str]:
        lo, hi = _date_bound(date_from, False), _date_bound(date_to, True)
        v_raw = (video or "").strip()
        v_id = v_raw if re.fullmatch(r"[A-Za-z0-9_-]{11}", v_raw) else ""
        m = re.search(r"(?:youtu\.be/|v=|/shorts/|/live/|/embed/)([A-Za-z0-9_-]{11})", v_raw)
        if m:
            v_id = m.group(1)
        literal = _norm(v_raw[1:-1].strip()) if (v_raw[:1], v_raw[-1:]) in (("«", "»"), ('"', '"')) else ""
        stems = [_stem(t) for t in _TOKEN_RE.findall(_norm(v_raw))] if v_raw and not v_id and not literal else []
        out: list[str] = []
        for vid, v in vids.items():
            if v_id and vid != v_id:
                continue
            d = str(v["upload_date"] or "")
            if lo and (not d or d < lo):
                continue
            if hi and (not d or d > hi):
                continue
            if literal and literal not in _norm(v["title"]):
                continue
            if stems:
                titles = [v["title"], *v.get("aliases", [])]
                tokens = (_TOKEN_RE.findall(_norm(title)) for title in titles)
                if not any(all(any(w.startswith(s) for w in words) for s in stems) for words in tokens):
                    continue
            out.append(vid)
        return out

    @staticmethod
    def _speaker_match(speaker: str, cand: Optional[str]) -> bool:
        if not speaker:
            return True
        a = _speaker_key(speaker)
        b = _speaker_key(cand or "")
        if not a or not b:
            return False
        if a == b:
            return True
        # Legacy plate alias for the SAME character: old plates wrote «Клод», newer ones «Клод Опус».
        # Reverse-name twins (Долк, Инимег, Корг, Невк, …) and distinct names (Гемма≠Гемини, Тостер≠ТостерГПТ) stay separate.
        if {a, b} == {"клод", "клодопус"}:
            return True
        # Match Russian case endings of the SAME speaker name (e.g. «Гемини»/«Дипсика»/«Мистраля»/«Клода»)
        # without ever conflating distinct names like «Гемма» vs «Гемини» or «Тостер» vs «ТостерГПТ».
        if a in ("гемма", "гемини", "тостер", "тостергпт", "чатгпт", "чаттвича"):
            return a == b
        if len(a) >= 5 and len(b) >= 5 and abs(len(a) - len(b)) <= 2:
            stem_len = min(len(a), len(b)) - 1
            if stem_len >= 4 and a[:stem_len] == b[:stem_len]:
                return True
        return False

    def _load_vectors(self, conn: sqlite3.Connection) -> None:
        st = Path(self.path).stat()
        key_row = conn.execute(
            "SELECT COUNT(*) AS n, COALESCE(MAX(p.id), 0) AS m "
            "FROM passages p JOIN videos v ON v.video_id = p.video_id "
            "WHERE p.vec IS NOT NULL AND v.stage = 'done'"
        ).fetchone()
        key = (int(key_row["n"]), int(key_row["m"]), int(st.st_mtime_ns), int(st.st_size))
        if key == self._vec_key:
            return
        rows = conn.execute(
            "SELECT p.id, p.video_id, p.start, p.end, p.speakers, p.vec "
            "FROM passages p JOIN videos v ON v.video_id = p.video_id "
            "WHERE p.vec IS NOT NULL AND v.stage = 'done' ORDER BY p.id"
        ).fetchall()
        vecs: list[np.ndarray] = []
        p_ids: list[int] = []
        p_meta: list[tuple[str, float, float, str]] = []
        dim: Optional[int] = None
        for r in rows:
            buf = r["vec"]
            if not buf or len(buf) % 2 != 0:
                continue
            arr = np.frombuffer(buf, dtype="<f2").astype(np.float32)
            if arr.size == 0 or not np.isfinite(arr).all():
                continue
            if dim is None:
                dim = int(arr.size)
            elif int(arr.size) != dim:
                continue
            nrm = float(np.linalg.norm(arr))
            if nrm <= 0.0:
                continue
            vecs.append(arr / nrm)
            p_ids.append(int(r["id"]))
            p_meta.append((r["video_id"], float(r["start"]), float(r["end"]), str(r["speakers"] or "")))
        if vecs:
            mat = np.stack(vecs).astype(np.float32)
        else:
            mat = np.zeros((0, 0), dtype=np.float32)
        self._p_ids = np.array(p_ids, dtype=np.int64)
        self._p_meta = p_meta
        self._p_mat = mat
        self._vec_key = key

    def related(self, video: str, t: Any, *, speaker: str = "", date_from: str = "", date_to: str = "",
                offset: int = 0, limit: int = 25) -> dict[str, Any]:
        """Query by example over the entire precomputed, normalized matrix."""
        with self._lock, closing(self._conn()) as conn:
            videos = self._videos(conn)
            ids = self._filter_videos(videos, video, "", "") if video else []
            if len(ids) != 1:
                return {"error": "уточни один исходный video и t", "video_ids": ids}
            self._load_vectors(conn)
            at = _parse_t(t)
            seeds = [i for i,(v,a,b,_) in enumerate(self._p_meta) if v == ids[0] and a<=at<=b]
            if not seeds:
                return {"error":"на этой секунде нет вектора, уточни t через read"}
            allowed = set(self._filter_videos(videos, "", date_from, date_to))
            sims = (self._p_mat @ self._p_mat[seeds].T).max(axis=1)
            ranked = [int(i) for i in np.argsort(-sims,kind="stable") if i not in seeds
                      and self._p_meta[i][0] in allowed and (not speaker or any(
                          self._speaker_match(speaker,s) for s in self._p_meta[i][3].split(",")))]
            offset = max(offset,0)
            rows = []
            for i in ranked[offset:offset+max(1,min(80,limit))]:
                v,a,b,who = self._p_meta[i]
                passage = conn.execute("SELECT text FROM passages WHERE id=?", (int(self._p_ids[i]),)).fetchone()
                rows.append(dict(video=v,title=videos[v]["title"],start=a,end=b,link=_link(v,a),
                                 speakers=who,similarity=round(float(sims[i]),4),text=str(passage[0])[:750]))
            end = offset+len(rows)
            return dict(seed=_link(ids[0],at), scanned=len(sims), candidates=len(ranked), results=rows,
                        next_offset=end if end<len(ranked) else None)

    # ---- actions ----
    def search(self, query: str, qvec: Optional[list[float]], *, speaker: str = "", video: str = "",
               date_from: str = "", date_to: str = "", order: str = "relevance", limit: int = 6,
               pool: int = 0) -> dict[str, Any]:
        """`pool` > 0: collection mode, up to `pool` candidates (vectors over the whole archive + words), each with `sim`."""
        limit = max(1, min(max(SEARCH_POOL, int(pool or 0)), int(limit or 6)))
        vec_top = max(300, int(pool or 0))
        fts_cap = max(600, int(pool or 0) * 2)
        with self._lock, closing(self._conn()) as conn:
            # Single read snapshot prevents TOCTOU KeyError while background worker writes new passages
            conn.execute("BEGIN DEFERRED")
            try:
                vids = self._videos(conn)
                filtered = self._filter_videos(vids, video, date_from, date_to)
                allowed = {vid for vid in filtered if vids[vid]["stage"] == "done"}
                res: dict[str, Any] = {
                    "applied": {"action": "search", "query": query, "speaker": speaker, "video": video,
                                "date_from": date_from, "date_to": date_to, "order": order},
                    "coverage": self._coverage(vids),
                }
                if not allowed:
                    res["results"] = []
                    res["hint"] = (
                        "видео найдены, но ещё не обработаны в архиве (action=videos покажет статус)"
                        if filtered else "под фильтры video/date не попало ни одно видео (action=videos покажет список)"
                    )
                    return res

                # Lightweight passage time-bounds ONLY for allowed videos (no full text scan!)
                al_list = sorted(allowed)
                ph = ",".join("?" for _ in al_list)
                p_bounds = conn.execute(
                    f"SELECT id, video_id, start, end FROM passages WHERE video_id IN ({ph}) ORDER BY video_id, start",
                    al_list,
                ).fetchall()
                by_vid_starts: dict[str, list[float]] = {}
                by_vid_rows: dict[str, list[tuple[int, float, float]]] = {}
                p_vid_start: dict[int, tuple[str, float]] = {}
                for r in p_bounds:
                    vid_r = str(r["video_id"])
                    pid_r, st_r, en_r = int(r["id"]), float(r["start"]), float(r["end"])
                    by_vid_starts.setdefault(vid_r, []).append(st_r)
                    by_vid_rows.setdefault(vid_r, []).append((pid_r, st_r, en_r))
                    p_vid_start[pid_r] = (vid_r, st_r)

                def passage_of(vid: str, t: float) -> Optional[int]:
                    starts = by_vid_starts.get(vid)
                    if not starts:
                        return None
                    rows_v = by_vid_rows[vid]
                    idx = bisect.bisect_right(starts, t + 0.5) - 1
                    for cand_i in (idx, idx - 1, idx + 1):
                        if 0 <= cand_i < len(rows_v):
                            pid_c, st_c, en_c = rows_v[cand_i]
                            if st_c - 0.5 <= t <= en_c + 0.5:
                                return pid_c
                    return None

                fused: dict[int, float] = {}
                sim_of: dict[int, float] = {}
                best_line: dict[int, sqlite3.Row] = {}
                modes: list[str] = []
                notes: list[str] = []
                toks = [t for t in _TOKEN_RE.findall(_norm(query)) if len(t) >= 2]
                if toks:
                    fts_terms: list[str] = []
                    for t in dict.fromkeys(toks):
                        for sv in self._fts_word_variants(_stem(t)):
                            fts_terms.append(f'"{sv}"*')
                    fts_q = " OR ".join(dict.fromkeys(fts_terms))
                    try:
                        # Filter allowed videos IN SQL before LIMIT so scoped searches never starve!
                        fts_lim = 2000 if order in ("oldest", "newest") else fts_cap
                        hits = conn.execute(
                            f"SELECT u.id, u.video_id, u.start, u.end, u.speaker, u.source, u.text "
                            f"FROM utterances_fts f JOIN utterances u ON u.id = f.utt_id "
                            f"WHERE utterances_fts MATCH ? AND u.video_id IN ({ph}) "
                            f"ORDER BY bm25(utterances_fts) LIMIT ?",
                            (fts_q, *al_list, fts_lim),
                        ).fetchall()
                    except sqlite3.OperationalError:
                        hits = []
                    rank = 0
                    stems_all = [_stem(t) for t in dict.fromkeys(toks) if len(t) >= 3]
                    all_words: dict[str, list[tuple[str, float]]] = {}
                    for h in hits:
                        if not self._speaker_match(speaker, h["speaker"]):
                            continue
                        if len(stems_all) >= 2:
                            words_h = _TOKEN_RE.findall(_norm(h["text"]))
                            if all(any(w.startswith(st) for w in words_h) for st in stems_all):
                                all_words.setdefault(str(h["speaker"] or "Неизвестно"), []).append(
                                    (str(h["video_id"]), float(h["start"])))
                        pid = passage_of(h["video_id"], float(h["start"]))
                        if pid is None or pid in best_line:
                            continue
                        best_line[pid] = h
                        fused[pid] = fused.get(pid, 0.0) + 1.0 / (RRF_K + rank)
                        rank += 1
                    modes.append("words")
                    if all_words:
                        # every speaker whose line holds ALL the query words, not only the top results: answers
                        # «who said this» completely (Embro 07.12 exam: Гемини found, Перплексити missed)
                        res["all_words_by_speaker"] = [
                            {"speaker": sp, "lines": len(v), "example": _link(v[0][0], v[0][1] - 2)}
                            for sp, v in sorted(all_words.items(), key=lambda kv: -len(kv[1]))[:12]]

                if qvec:
                    self._load_vectors(conn)
                    if self._p_mat.size:
                        if self._p_mat.shape[1] != len(qvec):
                            notes.append(
                                f"поиск по смыслу пропущен: размерность запроса ({len(qvec)}) != архива ({self._p_mat.shape[1]})"
                            )
                        else:
                            q = np.asarray(qvec, dtype=np.float32)
                            qn = float(np.linalg.norm(q))
                            if qn > 0.0 and np.isfinite(q).all():
                                q = q / qn
                                mask = np.array([
                                    (m[0] in allowed)
                                    and (not speaker or any(self._speaker_match(speaker, x) for x in m[3].split(",")))
                                    for m in self._p_meta
                                ], dtype=bool)
                                valid_idx = np.flatnonzero(mask)
                                if valid_idx.size:
                                    sims = (self._p_mat @ q)[valid_idx]
                                    top_k = min(int(valid_idx.size), vec_top)
                                    rel_ord = np.argsort(-sims)[:top_k]
                                    for rank, ri in enumerate(rel_ord):
                                        pid = int(self._p_ids[int(valid_idx[int(ri)])])
                                        if pid in p_vid_start:
                                            fused[pid] = fused.get(pid, 0.0) + 1.0 / (RRF_K + rank)
                                            sim_of[pid] = float(sims[int(ri)])
                                modes.append("meaning")

                if not query.strip() and speaker:
                    # Chronological SQL scan over ONLY allowed videos so order=oldest/newest is truly exact
                    ord_sql = "DESC" if order == "newest" else "ASC"
                    rows = conn.execute(
                        f"SELECT u.id, u.video_id, u.start, u.end, u.speaker, u.source, u.text "
                        f"FROM utterances u JOIN videos v ON v.video_id = u.video_id "
                        f"WHERE u.video_id IN ({ph}) "
                        f"ORDER BY v.upload_date {ord_sql}, u.start {ord_sql}",
                        al_list,
                    ).fetchall()
                    rank = 0
                    for h in rows:
                        if not self._speaker_match(speaker, h["speaker"]):
                            continue
                        pid = passage_of(h["video_id"], float(h["start"]))
                        if pid is not None and pid not in best_line:
                            best_line[pid] = h
                            fused[pid] = 1.0 / (RRF_K + rank)
                            rank += 1
                            if rank >= max(limit * 4, 48):
                                break
                    modes.append("speaker_lines")

                res["matched_by"] = modes
                if notes:
                    res["note"] = "; ".join(notes)

                all_pids = [pid for pid in fused if pid in p_vid_start]
                if order in ("oldest", "newest"):
                    # Sort ALL matched candidates chronologically BEFORE slicing [:limit]
                    all_pids.sort(
                        key=lambda p: (str(vids[p_vid_start[p][0]]["upload_date"] or ""), p_vid_start[p][1]),
                        reverse=(order == "newest"),
                    )
                    ranked = all_pids[:limit]
                else:
                    ranked = sorted(all_pids, key=lambda p: -fused[p])[:limit]

                p_by_id: dict[int, sqlite3.Row] = {}
                if ranked:
                    rph = ",".join("?" for _ in ranked)
                    for r in conn.execute(
                        f"SELECT id, video_id, start, end, speakers, text FROM passages WHERE id IN ({rph})",
                        ranked,
                    ).fetchall():
                        p_by_id[int(r["id"])] = r

                out: list[dict[str, Any]] = []
                for pid in ranked:
                    p = p_by_id.get(pid)
                    if p is None:
                        continue
                    v = vids.get(p["video_id"], {})
                    bl = best_line.get(pid)
                    at = float(bl["start"]) if bl is not None else float(p["start"])
                    end_at = float(bl["end"]) if bl is not None else float(p["end"])
                    if bl is not None and end_at - at > 12 and toks:
                        # a long line: point the link at the first query word inside it, not at its start
                        # (07.12: Фэйбл's «чай от тебя» sat 30 s into a line linked at its start)
                        stems_q = [_stem(t) for t in dict.fromkeys(toks) if len(t) >= 3]
                        hits_w: list[tuple[float, str]] = []
                        for wr in conn.execute("SELECT start, text FROM words WHERE video_id = ? AND start >= ? "
                                               "AND start <= ? ORDER BY idx", (p["video_id"], at, end_at)):
                            for w in _TOKEN_RE.findall(_norm(str(wr[1]))):
                                st_hit = next((st for st in stems_q if w.startswith(st)), None)
                                if st_hit:
                                    hits_w.append((float(wr[0]), st_hit))
                        if hits_w:
                            # where the most different query words meet within 8 s
                            best_t = max(hits_w, key=lambda h: (len({x[1] for x in hits_w if 0 <= x[0] - h[0] <= 8}),
                                                                -h[0]))[0]
                            at = max(at, best_t - 1.0)
                    item: dict[str, Any] = {
                        "id": pid,
                        "video_id": str(p["video_id"]),
                        "video": v.get("title", ""),
                        "date": _date_h(str(v.get("upload_date") or "")),
                        "at": _clock(at),
                        "start_sec": round(at, 2),
                        "end_sec": round(end_at, 2),
                        "link": _link(p["video_id"], at - 2),
                        "speakers": p["speakers"],
                        "text": str(p["text"])[:650],
                        "fused": round(fused.get(pid, 0.0), 5),
                    }
                    if pid in sim_of:
                        item["sim"] = round(sim_of[pid], 4)
                    if bl is not None:
                        src_b = str(bl["source"] or "")
                        item["line"] = f"{bl['speaker'] or 'Неизвестно'}: {str(bl['text'])[:240]}"
                        if src_b == "host_no_bubble":
                            item["attribution_basis"] = "host_no_bubble"
                            item["attribution_confidence"] = "inferred"
                            item["line_note"] = "без облака: приписано ведущему (проверяй контекст)"
                        else:
                            item["attribution_basis"] = src_b or "speech_bubble"
                            item["attribution_confidence"] = "observed"
                    out.append(item)
                res["results"] = out
                if not out:
                    res["hint"] = "ничего не нашлось: попробуй другие слова, без фильтров или action=videos"
                return res
            finally:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass

    def videos(self, *, video: str = "", date_from: str = "", date_to: str = "", order: str = "newest",
               offset: int = 0, limit: int = 200) -> dict[str, Any]:
        limit = max(1, min(200, int(limit or 200)))   # the whole channel in one call (Embro 20.12, #5667)
        offset = max(0, int(offset or 0))
        with self._lock, closing(self._conn()) as conn:
            vids = self._videos(conn)
            ids = self._filter_videos(vids, video, date_from, date_to)
            ord_low = str(order or "newest").strip().lower()
            if ord_low in ("alpha", "title", "az", "alphabetical"):
                ids.sort(key=lambda i: str(vids[i]["title"] or "").casefold())
            else:
                ids.sort(key=lambda i: str(vids[i]["upload_date"] or ""), reverse=(ord_low != "oldest"))
            page_ids = ids[offset:offset + limit]
            try:
                from .archive_games import games_by_video
                _gbv = games_by_video(conn)
            except Exception:
                _gbv = {}
            out = []
            for i in page_ids:
                v = vids[i]
                try:
                    roster = json.loads(v["roster_json"] or "[]")
                except Exception:
                    roster = []
                row_v: dict[str, Any] = {
                    "id": i, "title": v["title"], "date": _date_h(str(v["upload_date"] or "")),
                    "duration": _clock(float(v["duration_sec"] or 0)), "in_archive": v["stage"] == "done",
                    "players": ", ".join(str(x) for x in roster[:16]), "link": _link(i, 0),
                }
                if v.get("aliases"):
                    row_v["other_titles"] = v["aliases"]
                if _gbv:
                    row_v["games_count"] = len(_gbv.get(i, []))
                out.append(row_v)
            has_more = (offset + len(out)) < len(ids)
            return {"applied": {"action": "videos", "video": video, "date_from": date_from, "date_to": date_to,
                                "order": order, "offset": offset, "limit": limit},
                    "coverage": self._coverage(vids), "matched": len(ids), "offset": offset,
                    "has_more": has_more, "next_offset": (offset + len(out)) if has_more else None,
                    "videos": out}

    def events(self, queries, *, video="", date_from="", date_to="", speaker="", offset=0, limit=12):
        terms = []
        for phrase in queries[:8]:
            words = _TOKEN_RE.findall(_norm(str(phrase)))[:8]
            if not words:
                continue
            combos: list[list[str]] = [[]]
            for w in words:
                vs = self._fts_word_variants(w) if "е" in w else [w]
                combos = [c + [v] for c in combos for v in vs][:8]
            for c in combos:
                terms.append('"' + " ".join(c) + '"*')
        if not terms:
            return {"error": "Укажи queries с формулировками события"}
        offset, limit = max(0, offset), max(1, min(25, limit))
        with self._lock, closing(self._conn()) as conn:
            conn.execute("BEGIN")
            vids = self._videos(conn)
            scope = set(self._filter_videos(vids, video, date_from, date_to))
            if not scope:
                return dict(coverage=dict(self._coverage(vids), selected_videos=0, indexed_lines=0,
                            examined_matches=0, truncated=False), candidates=0, events=[], next_offset=None)
            spk_names = self._speaker_names(conn, speaker) if speaker else []
            if speaker and not spk_names:
                return dict(coverage=dict(self._coverage(vids), selected_videos=len(scope), indexed_lines=0,
                            examined_matches=0, truncated=False), candidates=0, events=[], next_offset=None)
            clauses = ["utterances_fts MATCH ?"]
            q_params: list[Any] = [" OR ".join(dict.fromkeys(terms))]
            if len(scope) < len(vids):
                al_list = sorted(scope)
                clauses.append(f"u.video_id IN ({','.join('?' for _ in al_list)})")
                q_params.extend(al_list)
            if spk_names:
                clauses.append(f"u.speaker IN ({','.join('?' for _ in spk_names)})")
                q_params.extend(spk_names)
            hits = conn.execute(
                "SELECT u.video_id,u.start,u.end,u.speaker,u.id FROM utterances_fts f "
                f"JOIN utterances u ON u.id=f.utt_id WHERE {' AND '.join(clauses)} "
                "ORDER BY u.video_id,u.start,u.id LIMIT 50001",
                tuple(q_params),
            ).fetchall()
            windows = []
            for row in hits[:50000]:
                vid = row["video_id"]
                if vid not in scope:
                    continue
                start, end = max(0, row["start"] - 15), row["end"] + 15
                if (windows and windows[-1]["video"] == vid and windows[-1]["end"] >= start
                        and end - windows[-1]["start"] <= 120):
                    windows[-1]["end"] = max(windows[-1]["end"], end)
                    windows[-1]["hits"].append(row["id"])
                else:
                    windows.append(dict(video=vid, start=start, end=end, hits=[row["id"]],
                                        title=vids[vid]["title"], url=_link(vid, row["start"])))
            page = windows[offset:offset + limit]
            for w in page:
                lines = conn.execute("""SELECT id,start,speaker,text FROM utterances WHERE video_id=?
                    AND start BETWEEN ? AND ? ORDER BY start,id LIMIT 33""",
                    (w["video"], w["start"], w["end"])).fetchall()
                w["context_clipped"] = len(lines) > 32
                w["lines"] = [dict(r) for r in lines[:32]]
                w["speakers"] = sorted({r["speaker"] for r in lines[:32] if r["speaker"]})
            return dict(coverage=dict(self._coverage(vids), selected_videos=len(scope),
                        indexed_lines=sum(vids[v]["n_utterances"] or 0 for v in scope),
                        examined_matches=min(50000, len(hits)), truncated=len(hits) > 50000),
                        candidates=len(windows), events=page,
                        next_offset=offset+limit if len(windows) > offset+limit else None)

    def read(self, *, video: str, t: Any = 0, window: float = 150.0) -> dict[str, Any]:
        with self._lock, closing(self._conn()) as conn:
            vids = self._videos(conn)
            ids = self._filter_videos(vids, video, "", "")
            base = {"applied": {"action": "read", "video": video, "t": str(t)}, "coverage": self._coverage(vids)}
            if not ids:
                terms = {_stem(t) for t in _TOKEN_RE.findall(_norm(video))}
                candidates = []
                for key,v in vids.items():
                    tokens = _TOKEN_RE.findall(_norm(v["title"]))
                    matches = [w for w in terms if any(t.startswith(w) for t in tokens)]
                    if matches:
                        candidates.append(dict(id=key,title=v["title"],matched=sorted(matches)))
                return {**base, "error":"точного видео нет, возможные совпадения по части названия",
                        "candidates": sorted(candidates,key=lambda x:-len(x["matched"]))[:12]}
            if len(ids) > 1:
                return {**base, "error": "под название подходит несколько видео, уточни",
                        "candidates": [{"id": i, "title": vids[i]["title"], "date": _date_h(str(vids[i]["upload_date"] or ""))}
                                       for i in ids[:8]]}
            vid = ids[0]
            t0 = _parse_t(t)
            rows = conn.execute(
                "SELECT start, end, speaker, source, text FROM utterances WHERE video_id = ? AND end >= ? AND start <= ? "
                "ORDER BY start", (vid, t0 - 5.0, t0 + window),
            ).fetchall()
            lines, used = [], 0
            for r in rows:
                src_tag = " [без облака→ведущий]" if str(r["source"] or "") == "host_no_bubble" else ""
                ln = (f"[{_clock(r['start'])} t={int(r['start'])}] {r['speaker'] or 'Неизвестно'}{src_tag}: "
                      f"{r['text']}")
                if used + len(ln) > 7500:
                    lines.append("… (дальше: read с t=" + _clock(r["start"]) + ")")
                    break
                lines.append(ln)
                used += len(ln) + 1
            v = vids[vid]
            return {**base, "video": v["title"], "date": _date_h(str(v["upload_date"] or "")),
                    "link": _link(vid, t0), "link_template": f"https://youtu.be/{vid}?t=<t реплики>",
                    "in_archive": v["stage"] == "done", "transcript": "\n".join(lines)}

    @staticmethod
    def _fts_word_variants(raw_word: str) -> list[str]:
        """Generate exact FTS5 query variants accounting for Russian е/ё."""
        rw = (raw_word or "").strip().lower()
        nw = rw.replace("ё", "е")
        cands = {rw, nw}
        # Add single-char е->ё variants (e.g. все->всё, идет->идёт, придется->придётся)
        e_pos = [i for i, ch in enumerate(nw) if ch == "е"]
        for idx in e_pos[:4]:
            cands.add(nw[:idx] + "ё" + nw[idx + 1 :])
        return sorted(c for c in cands if c)

    def _speaker_names(self, conn: sqlite3.Connection, speaker: str) -> list[str]:
        """Archive speaker labels that answer to `speaker` (symmetric «Клод» <-> «Клод Опус», «Флэш» <-> «Гемини Флэш»)."""
        if not speaker:
            return []
        names = [str(r[0]) for r in conn.execute("SELECT DISTINCT speaker FROM utterances WHERE speaker IS NOT NULL")]
        return [n for n in names if self._speaker_match(speaker, n)]

    @staticmethod
    def _has_cuts(conn: sqlite3.Connection) -> bool:
        return bool(conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'word_cuts'").fetchone())

    def _aligned_videos(self, conn: sqlite3.Connection) -> set[str]:
        try:
            return {str(r[0]) for r in conn.execute(
                "SELECT DISTINCT video_id FROM word_cuts WHERE score IS NOT NULL").fetchall()}
        except sqlite3.OperationalError:
            return set()

    def words(
        self,
        query: str,
        *,
        speaker: str = "",
        video: str = "",
        date_from: str = "",
        date_to: str = "",
        limit: int = 5,
    ) -> dict[str, Any]:
        """Every query word as clips of `speaker` saying it, best first, for word mashups.

        A clip is the word's own audio: cut points from forced alignment (`word_cuts`, tools/word_align.py in the
        archive) when the video has them, else the caption start and a length guessed from the letters. Ranking
        prefers aligned words with a pause on both sides, said in a bubble line (not at a speaker change) and
        without music under them, spread over different videos. A word the speaker never said in that form gets
        `near_forms` (the same stem in other forms) so the caller can pick one or voice the word by TTS.
        07.12: the speaker filter now runs inside SQL, before any limit (it ran after a 450-row cap, so rare
        speakers «had no» common words: Девстраль «в» 37 times in the archive, reported missing)."""
        lim = max(1, min(12, int(limit or 5)))
        raw_tokens = _TOKEN_RE.findall((query or "").lower())
        unique_pairs: list[tuple[str, str]] = []
        seen_norm: set[str] = set()
        for rt in raw_tokens:
            nt = _norm(rt)
            if nt and nt not in seen_norm:
                seen_norm.add(nt)
                unique_pairs.append((rt, nt))
                if len(unique_pairs) >= 40:
                    break

        with self._lock, closing(self._conn()) as conn:
            vids = self._videos(conn)
            filtered = self._filter_videos(vids, video, date_from, date_to)
            allowed = {vid for vid in filtered if vids[vid]["stage"] == "done"}
            base: dict[str, Any] = {
                "applied": {"action": "words", "query": query, "speaker": speaker, "video": video,
                            "date_from": date_from, "date_to": date_to, "limit": lim},
                "coverage": self._coverage(vids),
                "tokens_order": [_norm(t) for t in raw_tokens],
            }
            if not unique_pairs:
                return {**base, "error": "пустой query: передай слово или строчку песни для поиска таймкодов"}
            spk_names = self._speaker_names(conn, speaker)
            if speaker and not spk_names:
                return {**base, "error": f"говорящего «{speaker}» нет в архиве (точный список: action=schema)"}
            if not allowed:
                return {**base, "unique_words": len(unique_pairs), "found_words": 0,
                        "missing_words": [nt for _, nt in unique_pairs], "coverage_pct": 0.0, "words": {}}
            has_cuts = self._has_cuts(conn)
            al_list = sorted(allowed)
            vph = ",".join("?" for _ in al_list)
            sph = ",".join("?" for _ in spk_names)
            spk_sql = f" AND u.speaker IN ({sph})" if spk_names else ""
            hits_by_word: dict[str, list[dict[str, Any]]] = {}
            near: dict[str, list[dict[str, Any]]] = {}
            missing: list[str] = []

            def utts_for(fts_q: str) -> list[sqlite3.Row]:
                try:
                    return conn.execute(
                        "SELECT u.id, u.video_id, u.start, u.end, u.speaker, u.source, u.text "
                        "FROM utterances_fts f JOIN utterances u ON u.id = f.utt_id "
                        f"WHERE utterances_fts MATCH ? AND u.video_id IN ({vph}){spk_sql}",
                        (fts_q, *al_list, *spk_names)).fetchall()
                except sqlite3.OperationalError:
                    return []

            for raw_w, norm_w in unique_pairs:
                def _extract_word_cands(utts_in: list[sqlite3.Row], target_forms: set[str], penalty: float = 0.0) -> list[tuple[float, dict[str, Any]]]:
                    if len(utts_in) > WORDS_UTT_CAP:
                        aligned_v = self._aligned_videos(conn) if has_cuts else set()
                        per_vid: dict[str, int] = {}

                        def _prio(u: sqlite3.Row) -> tuple[int, int, int, int]:
                            v = str(u["video_id"])
                            per_vid[v] = per_vid.get(v, 0) + 1
                            txt = _norm(u["text"])
                            return (0 if v in aligned_v else 1,
                                    0 if str(u["source"] or "") in ("bubble", "voice") else 1,
                                    1 if ("[музыка]" in txt or "[music]" in txt) else 0,
                                    per_vid[v])
                        utts_in = sorted(utts_in, key=_prio)[:WORDS_UTT_CAP]
                    local: list[tuple[float, dict[str, Any]]] = []
                    for u in utts_in:
                        vid = str(u["video_id"])
                        u_st, u_en = float(u["start"]), float(u["end"])
                        cut_cols = ", c.cut_start, c.cut_end, c.clean_before, c.clean_after, c.score" if has_cuts else ""
                        cut_join = " LEFT JOIN word_cuts c USING(video_id, idx)" if has_cuts else ""
                        w_rows = conn.execute(
                            f"SELECT w.idx, w.start, w.end, w.text{cut_cols} FROM words w{cut_join} "
                            "WHERE w.video_id = ? AND w.start >= ? AND w.start <= ? ORDER BY w.idx",
                            (vid, u_st - 0.35, u_en + 0.05)).fetchall()
                        music = "[музыка]" in _norm(u["text"]) or "[music]" in _norm(u["text"])
                        for k, wr in enumerate(w_rows):
                            wr_toks = _TOKEN_RE.findall(_norm(str(wr["text"] or "")))
                            matched_tok = next((tk for tk in wr_toks if tk in target_forms), "")
                            if not matched_tok:
                                continue
                            ws, we = float(wr["start"]), float(wr["end"])
                            letters = len(matched_tok)
                            guess = 0.10 + 0.065 * letters
                            aligned = has_cuts and wr["cut_start"] is not None and wr["score"] is not None   # v2 = aligned
                            if aligned:
                                st, en = float(wr["cut_start"]), float(wr["cut_end"])
                                clean_b, clean_a = bool(wr["clean_before"]), bool(wr["clean_after"])
                                al_score = float(wr["score"] or 0.0)
                            else:
                                st, en = ws, min(we, ws + guess + 0.08)   # the ear check widens a clipped head
                                clean_b = clean_a = False
                                al_score = 0.0
                            dur = en - st
                            punct_after = bool(re.search(r"[.,!?;:…]$", str(wr["text"] or "").strip()))
                            score = -penalty
                            score += 2.0 * al_score if aligned else -0.6
                            score += 0.5 * clean_b + 0.7 * clean_a + 0.3 * punct_after
                            score -= 0.8 * music
                            score -= 0.5 * (str(u["source"] or "") not in ("bubble", "voice"))
                            score -= 0.3 * (k == 0 or k == len(w_rows) - 1)
                            score -= 3.0 * _in_unopened_quote_spillover(str(u["text"] or ""), matched_tok)
                            score -= 1.5 * max(0.0, abs(dur - guess) - 0.25)
                            local.append((score, {
                                "video_id": vid,
                                "video": str(vids.get(vid, {}).get("title") or ""),
                                "date": _date_h(str(vids.get(vid, {}).get("upload_date") or "")),
                                "at": _clock(st),
                                "start_sec": round(st, 3),
                                "end_sec": round(en, 3),
                                "duration_sec": round(dur, 3),
                                "word": str(wr["text"] or "").strip(),
                                "speaker": str(u["speaker"] or ""),
                                "aligned": bool(aligned),
                                "clean": bool(clean_b and clean_a),
                                "music_under": music,
                                "quality": round(score, 2),
                                "context": str(u["text"] or "")[:140],
                                "link": _link(vid, st),
                                **({"asr_variant": True} if penalty > 0.0 else {}),
                            }))
                    return local

                utts = utts_for(" OR ".join(f'"{v}"' for v in self._fts_word_variants(raw_w)))
                # 08.12: «в» or «это» of Тостер is in ~3000 lines, one words-query per line took 13 s (50 s on
                # Kubik). Only the best few clips are used: hear the likeliest lines (aligned videos, speech bubbles,
                # no music, spread over videos), at most WORDS_UTT_CAP of them.
                utts = [u for u in utts if norm_w in _TOKEN_RE.findall(_norm(u["text"]))]
                cands = _extract_word_cands(utts, {norm_w}, penalty=0.0)
                if len(cands) < lim and len(norm_w) >= 4:
                    # Same-sound ASR homophones (e.g. «гимини»/«гемени» for «гемини», «гема» for «гемма», «щастье» for
                    # «счастье», «мущина» for «мужчина»): the character spoke the exact word; pick_clip verifies by ear.
                    import difflib as _dl
                    from .archive_find import phon as _phon, vocab_for as _vocab_for
                    voc_w = _vocab_for(self, conn)
                    pw = _phon(norm_w)
                    homophones = {
                        w for w in voc_w.by_phon.get(pw, ())
                        if w != norm_w and abs(len(w) - len(norm_w)) <= 1
                        and _dl.SequenceMatcher(None, norm_w, w).ratio() >= 0.72
                    }
                    if homophones:
                        h_fts = " OR ".join(
                            f'"{v}"' for hm in sorted(homophones)[:16] for v in self._fts_word_variants(hm)
                        )
                        h_utts = [
                            u for u in utts_for(h_fts)
                            if any(tk in homophones for tk in _TOKEN_RE.findall(_norm(u["text"])))
                        ]
                        cands.extend(_extract_word_cands(h_utts, homophones, penalty=0.35))
                cands.sort(key=lambda x: -x[0])
                picked: list[dict[str, Any]] = []
                used_vids: set[str] = set()
                for pass_i in (0, 1):                       # distinct videos first, then the rest
                    for _sc, cd in cands:
                        if len(picked) >= lim:
                            break
                        if cd in picked or (pass_i == 0 and cd["video_id"] in used_vids):
                            continue
                        picked.append(cd)
                        used_vids.add(cd["video_id"])
                if picked:
                    hits_by_word[norm_w] = picked
                    continue
                missing.append(norm_w)
                st_w = _stem(norm_w)
                forms: dict[str, list[sqlite3.Row]] = {}
                if len(norm_w) == 3 and norm_w[2] in "аяеуюиы":
                    # 3-letter Russian nouns/names in another case («Асе» -> «Ася»/«Асю»/«Аси», #763723)
                    sibs = [norm_w[:2] + v for v in "аяеуюиы" if norm_w[:2] + v != norm_w]
                    sib_q = " OR ".join(f'"{v}"' for sb in sibs for v in self._fts_word_variants(sb))
                    for u in utts_for(sib_q):
                        for tk in _TOKEN_RE.findall(_norm(u["text"])):
                            if tk in sibs:
                                forms.setdefault(tk, []).append(u)
                for u in utts_for(f'"{st_w}"*') if len(st_w) >= 3 else []:
                    for tk in _TOKEN_RE.findall(_norm(u["text"])):
                        if tk.startswith(st_w) and tk != norm_w:
                            forms.setdefault(tk, []).append(u)
                from .archive_find import vocab_for
                variants = {x["form"] for x in vocab_for(self, conn).variants(norm_w)} - set(forms) - {norm_w}
                if variants:
                    for u in utts_for(" OR ".join(f'"{v}"' for v in variants)):
                        for tk in _TOKEN_RE.findall(_norm(u["text"])):
                            if tk in variants:
                                forms.setdefault(tk, []).append(u)
                near[norm_w] = [
                    {"form": f, "count": len(us), "example": _link(str(us[0]["video_id"]), float(us[0]["start"]) - 1)}
                    for f, us in sorted(forms.items(), key=lambda kv: -len(kv[1]))]

            found_cnt = len(hits_by_word)
            out = {
                **base,
                "unique_words": len(unique_pairs),
                "found_words": found_cnt,
                "missing_words": missing,
                "coverage_pct": round(100.0 * found_cnt / max(1, len(unique_pairs)), 1),
                "aligned_archive": has_cuts,
                "words": hits_by_word,
            }
            if near:
                out["near_forms"] = {k: v for k, v in near.items() if v}
                out["missing_hint"] = ("нет у этого говорящего в такой форме: возьми близкую форму из near_forms или "
                                       "озвучь слово его голосом (fetch_archive_words делает это сам, tts_fill=True)")
            return out

    def phrases(self, text: str, *, speaker: str, limit: int = 3, max_len: int = PHRASE_MAX) -> dict[str, Any]:
        """Runs of 2+ consecutive words of `text` that `speaker` said in ONE line, longest first, left to right.

        A run is cut as one clip: the character's own intonation, one room and one loudness instead of a hop
        between videos on every word (Embro 08.12: «не только отдельные слова, а целые подходящие фразы»).
        chunks: [{"start": token index in text, "len", "phrase", "cands": [same fields as words()]}]."""
        toks = [_norm(t) for t in _TOKEN_RE.findall((text or "").lower())]
        if len(toks) < 2 or not speaker:
            return {"chunks": []}
        lim = max(1, min(8, int(limit or 3)))
        with self._lock, closing(self._conn()) as conn:
            vids = self._videos(conn)
            allowed = {v for v, row in vids.items() if row["stage"] == "done"}
            spk = self._speaker_names(conn, speaker)
            if not spk or not allowed:
                return {"chunks": []}
            has_cuts = self._has_cuts(conn)
            chunks: list[dict[str, Any]] = []
            i = 0
            while i < len(toks) - 1:
                found = None
                for n in range(min(max_len, len(toks) - i), 1, -1):
                    cands = self._phrase_cands(conn, toks[i:i + n], spk, allowed, vids, has_cuts, lim)
                    if cands:
                        found = (n, cands)
                        break
                if found:
                    chunks.append({"start": i, "len": found[0], "phrase": " ".join(toks[i:i + found[0]]),
                                   "cands": found[1]})
                    i += found[0]
                else:
                    i += 1
            return {"chunks": chunks}

    def _phrase_cands(self, conn: sqlite3.Connection, seq: list[str], spk: list[str], allowed: set[str],
                      vids: dict[str, dict[str, Any]], has_cuts: bool, lim: int) -> list[dict[str, Any]]:
        n = len(seq)
        # FTS5 does not fold ё into е: every spelling of the run, capped (most words have no е at all)
        combos: list[list[str]] = [[]]
        for t in seq:
            vs = self._fts_word_variants(t) if "е" in t else [t]
            combos = [c + [v] for c in combos for v in vs][:24]
        q = " OR ".join('"' + " ".join(c) + '"' for c in combos)
        sph = ",".join("?" for _ in spk)
        try:
            utts = conn.execute(
                "SELECT u.id, u.video_id, u.start, u.end, u.speaker, u.source, u.text "
                "FROM utterances_fts f JOIN utterances u ON u.id = f.utt_id "
                f"WHERE utterances_fts MATCH ? AND u.speaker IN ({sph}) LIMIT 80", (q, *spk)).fetchall()
        except sqlite3.OperationalError:
            return []
        cut_cols = ", c.cut_start, c.cut_end, c.clean_before, c.clean_after, c.score" if has_cuts else ""
        cut_join = " LEFT JOIN word_cuts c USING(video_id, idx)" if has_cuts else ""
        scored: list[tuple[float, dict[str, Any]]] = []
        for u in utts:
            vid = str(u["video_id"])
            if vid not in allowed:
                continue
            u_toks = _TOKEN_RE.findall(_norm(u["text"]))
            pos = next((p for p in range(len(u_toks) - n + 1) if u_toks[p:p + n] == seq), -1)
            if pos < 0:
                continue
            u_st, u_en = float(u["start"]), float(u["end"])
            rows = conn.execute(
                f"SELECT w.idx, w.start, w.end, w.text{cut_cols} FROM words w{cut_join} "
                "WHERE w.video_id = ? AND w.start >= ? AND w.start <= ? ORDER BY w.idx",
                (vid, u_st - 0.35, u_en + 0.05)).fetchall()
            flat = [(r, t) for r in rows for t in _TOKEN_RE.findall(_norm(str(r["text"] or "")))]
            k = next((p for p in range(len(flat) - n + 1) if [t for _r, t in flat[p:p + n]] == seq), -1)
            if k < 0:
                continue
            r0, r1 = flat[k][0], flat[k + n - 1][0]
            aligned = bool(has_cuts and r0["score"] is not None and r1["score"] is not None
                           and r0["cut_start"] is not None and r1["cut_end"] is not None)
            if aligned:
                st, en = float(r0["cut_start"]), float(r1["cut_end"])
            else:
                st = float(r0["start"])
                en = min(float(r1["end"]), float(r1["start"]) + 0.18 + 0.065 * len(seq[-1]))
            dur = en - st
            if not (0.12 * n <= dur <= 0.75 * n + 0.6):
                continue
            music = "[музыка]" in _norm(u["text"]) or "[music]" in _norm(u["text"])
            last_txt = str(r1["text"] or "").strip()
            score = 1.0 * aligned + 0.3 * bool(re.search(r"[.,!?;:…]$", last_txt))
            score += 0.5 * (str(u["source"] or "") in ("bubble", "voice")) - 0.8 * music
            score -= 3.0 * _in_unopened_quote_spillover(str(u["text"] or ""), " ".join(seq))
            score += 0.2 * (pos == 0) + 0.2 * (pos + n == len(u_toks))      # a whole sentence edge: natural intonation
            scored.append((score, {
                "video_id": vid, "video": str(vids.get(vid, {}).get("title") or ""),
                "date": _date_h(str(vids.get(vid, {}).get("upload_date") or "")), "at": _clock(st),
                "start_sec": round(st, 3), "end_sec": round(en, 3), "duration_sec": round(dur, 3),
                "word": " ".join(str(r["text"] or "").strip() for r, _t in flat[k:k + n]),
                "speaker": str(u["speaker"] or ""), "aligned": aligned, "clean": False, "music_under": music,
                "quality": round(score, 2), "context": str(u["text"] or "")[:140], "link": _link(vid, st),
                "phrase_len": n,
            }))
        scored.sort(key=lambda x: -x[0])
        picked: list[dict[str, Any]] = []
        used: set[str] = set()
        for pass_i in (0, 1):
            for _sc, cd in scored:
                if len(picked) >= lim:
                    break
                if cd in picked or (pass_i == 0 and cd["video_id"] in used):
                    continue
                picked.append(cd)
                used.add(cd["video_id"])
        return picked

    def schema(self) -> dict[str, Any]:
        with self._lock, closing(self._conn()) as conn:
            vids = self._videos(conn)
            span = conn.execute("SELECT MIN(upload_date), MAX(upload_date), ROUND(SUM(duration_sec)/3600.0, 1) "
                                "FROM videos WHERE stage = 'done'").fetchone()
            n_utt = conn.execute("SELECT COUNT(*) FROM utterances").fetchone()[0]
            try:
                chars = [r[0] for r in conn.execute("SELECT name FROM characters ORDER BY bubbles DESC")]
            except sqlite3.Error:
                chars = []
            guide = SCHEMA_GUIDE
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='word_counts'").fetchone():
                guide += ("\n• word_counts(form,n,videos) — отдельные слова субтитров готовых выпусков в нижнем регистре, "
                          "с пунктуацией как в words. Частота n и число видео для каждой формы. "
                          "SELECT form,n,videos FROM word_counts WHERE form GLOB 'свет*' ORDER BY n DESC. "
                          "Для объединения форм суммируй n, число видео пересекается. Отбор по персонажу и дате через words и utterances.")
            return {"applied": {"action": "schema"}, "coverage": self._coverage(vids),
                    "archive": {"videos": sum(1 for v in vids.values() if v["stage"] == "done"),
                                "dates": f"{_date_h(str(span[0] or ''))} — {_date_h(str(span[1] or ''))}",
                                "hours": span[2], "utterances": n_utt, "characters": chars},
                    "guide": guide}

    def sql(self, query: str, params: Optional[list[Any]] = None, limit: int = 50,
            timeout_s: float = 6.0) -> dict[str, Any]:
        """One read-only SELECT. Safety is SQLite's own: ro URI + query_only + an authorizer that allows only
        SELECT/READ/FUNCTION/RECURSIVE (no ATTACH, PRAGMA, writes), a progress-handler timeout and a row cap."""
        q = (query or "").strip().rstrip(";").strip()
        base: dict[str, Any] = {"applied": {"action": "sql", "sql": q[:500]}}
        if not q:
            return {**base, "error": "пустой sql: нужен один SELECT (action=schema покажет таблицы и примеры)"}
        if ";" in q.replace("';'", ""):
            return {**base, "error": "только один запрос за вызов"}
        lim = max(1, min(SQL_MAX_ROWS, _safe_int(limit, 200)))
        allowed = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION,
                   getattr(sqlite3, "SQLITE_RECURSIVE", 33)}

        def _auth(action: int, arg1: Any, *_a: Any) -> int:
            if action in allowed:
                return sqlite3.SQLITE_OK
            # FTS5 reads its own state with this read-only pragma (no argument = no change)
            if action == sqlite3.SQLITE_PRAGMA and arg1 == "data_version" and not _a[0]:
                return sqlite3.SQLITE_OK
            return sqlite3.SQLITE_DENY

        with self._lock, closing(self._conn()) as conn:
            conn.execute("PRAGMA query_only = ON")
            _unicode_case(conn)
            conn.set_authorizer(_auth)
            deadline = time.monotonic() + timeout_s
            conn.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 2000)
            t0 = time.monotonic()
            try:
                cur = conn.execute(q, [str(p) for p in (params or [])])
                cols = [d[0] for d in (cur.description or ())]
                fetched = cur.fetchmany(max(lim + 1, SQL_COUNT_CAP + 1))   # count them all, show `lim`
            except sqlite3.DatabaseError as e:
                msg = str(e)
                if "interrupted" in msg.lower():
                    msg = f"запрос прерван по таймауту {timeout_s:.0f} с: сузь выборку (video_id, LIMIT) или используй FTS"
                elif "not authorized" in msg.lower():
                    msg = "запрещено: база только для чтения, разрешён один SELECT"
                elif "no such" in msg.lower():
                    msg += " (action=schema покажет таблицы и поля)"
                return {**base, "error": f"SQL: {msg}"[:400]}
            finally:
                conn.set_progress_handler(None, 0)
                conn.set_authorizer(None)
            total = len(fetched)
            needles = [m.lower().replace("ё", "е") for m in re.findall(r"(?i)like\s+'%([^%'_]{2,40})%'", q)]
            needles += [m.lower().replace("ё", "е").rstrip("*") for m in re.findall(r"(?i)match\s+'([^'\s\"]{2,40})'", q)]

            def _cell(v: str, cap: int) -> str:
                if len(v) <= cap:
                    return v
                low = v.lower().replace("ё", "е")
                pos = min((i for i in (low.find(n) for n in needles if n) if i >= 0), default=-1)
                if pos < 0:
                    return v[:cap] + "…"
                a0 = max(0, pos - cap // 3)
                return ("…" if a0 else "") + v[a0:a0 + cap] + "…"

            def _rows(cap: int) -> tuple[list[dict[str, Any]], int]:
                out_rows: list[dict[str, Any]] = []
                used = 0
                for r in fetched[:lim]:
                    row: dict[str, Any] = {}
                    for c, v in zip(cols, tuple(r)):
                        if isinstance(v, (bytes, bytearray, memoryview)):
                            v = f"<blob {len(bytes(v))} байт>"
                        elif isinstance(v, str):
                            v = _cell(v, cap)
                        row[c] = v
                    vid_v = row.get("video_id")
                    t_v = next((row[k] for k in ("start", "t", "at", "sec") if isinstance(row.get(k), (int, float))), None)
                    if isinstance(vid_v, str) and re.fullmatch(r"[A-Za-z0-9_-]{11}", vid_v) and "link" not in row:
                        row["link"] = _link(vid_v, (t_v or 0) - 2 if t_v else 0)
                    used += len(json.dumps(row, ensure_ascii=False))
                    if used > SQL_MAX_CHARS:
                        break
                    out_rows.append(row)
                return out_rows, used

            # 08.12 (#763225): Gemma's 400-char lines filled the budget at 8 of 24 rows and the answer called the 8
            # «all». Long texts shrink to a snippet around the searched word until every row fits.
            for cap in (SQL_MAX_CELL, 260, 160, 90):
                rows_out, _used = _rows(cap)
                if len(rows_out) >= min(lim, total):
                    break
            shown = len(rows_out)
            out = {**base, "columns": cols, "row_count": shown,
                   "rows_total": (f"{SQL_COUNT_CAP}+" if total > SQL_COUNT_CAP else total),
                   "truncated": shown < total, "elapsed_ms": int((time.monotonic() - t0) * 1000), "rows": rows_out}
            if shown < total:
                out["note"] = (f"показано {shown} из {out['rows_total']} строк — это НЕ полный список: не называй показанное "
                               "«всеми»; дочитай остальное (LIMIT/OFFSET, узкий фильтр) или посчитай COUNT/GROUP BY")
            return out


def chat_allowed(settings: Any, chat_id: int, *, extra_chats: str = "") -> bool:
    raw_base = str(getattr(settings, "toster_archive_chats", "") or "")
    # Legacy panel overrides cannot expand the TosterScript fandom boundary (Тостерчат, Светомафия, Гетерошиппы нейромафии).
    raw = raw_base
    ids = {int(x) for x in re.findall(r"-?\d+", raw)}
    return int(chat_id) in ids & {-1002567687026, -1001953788663, -1003931608844}


def offered(settings: Any, chat_id: int, *, extra_chats: str = "") -> bool:
    return chat_allowed(settings, chat_id, extra_chats=extra_chats) and TosterArchive.get(
        str(getattr(settings, "toster_archive_db", ""))
    ).available()


def _safe_int(v: Any, default: int) -> int:
    try:
        return int(v) if v is not None and str(v).strip() != "" else default
    except (TypeError, ValueError):
        return default


def _queries(args: dict[str, Any]) -> list[str]:
    """Wordings from `query` and `queries` together: 15.12 four calls in a row passed only `queries`, the search took the
    empty `query` and answered «ничего не нашлось»."""
    raw = args.get("queries")
    more = raw if isinstance(raw, (list, tuple)) else [raw]
    return list(dict.fromkeys(t for t in (str(x or "").strip() for x in (args.get("query"), *more)) if t))[:8]


async def _vectors(ctx: Any, texts: list[str]) -> list[list[float]]:
    if not texts or ctx.llm is None:
        return []
    try:
        return list(await ctx.llm.embed_texts(texts) or [])
    except Exception:  # noqa: BLE001 - the words still answer; the caller says that meaning was off
        return []


def _unused_text(args: dict[str, Any]) -> dict[str, Any]:
    fields = [key for key in ("query", "queries") if args.get(key)]
    return {"ignored": fields, "filter_note": "Текст запроса не применялся. Для названия или ID есть video, для периода date_from и date_to."} if fields else {}


def _search_kw(args: dict[str, Any]) -> dict[str, str]:
    return {"video": str(args.get("video") or ""), "date_from": str(args.get("date_from") or ""),
            "date_to": str(args.get("date_to") or "")}


async def _search_top(arch: "TosterArchive", qs: list[str], vecs: list[list[float]], who: str, args: dict[str, Any],
                      order: str, show: int) -> dict[str, Any]:
    """Chronological lists and speaker-only browsing: the first places in time, no judging."""
    parts = [await asyncio.to_thread(
        arch.search, q, vecs[i] if i < len(vecs) else None, speaker=who, order=order or "relevance",
        limit=show, **_search_kw(args)) for i, q in enumerate(qs or [""])]
    res = parts[0]
    items: dict[int, dict[str, Any]] = {}
    for part in parts:
        for x in part["results"]:
            items.setdefault(x["id"], x)
    ranked = list(items.values())
    if order in ("oldest", "newest"):
        ranked.sort(key=lambda x: (x["date"][6:] + x["date"][3:5] + x["date"][:2], x["start_sec"]), reverse=order == "newest")
    res["results"] = [{k: v for k, v in x.items() if k not in ("id", "fused", "sim")} for x in ranked[:show]]
    if res["results"]:
        res.pop("hint", None)
    if qs and not vecs:
        note = "поиск по смыслу недоступен (эмбеддинги не ответили), искал только по словам"
        res["note"] = f"{res['note']}; {note}" if res.get("note") else note
    return {"ok": True, **res}


async def _judge(llm: Any, task: str, items: list[dict[str, Any]], video_games: dict[str, list]) -> dict[int, tuple[float, float]]:
    """Decision-1, two questions per passage in one call: does it show what was asked (an answer), does it touch it
    at all (a «может быть»). With one lenient question 8 «dragon-donkey donation» moments came back, 1–2 of them real (M7, 20.12)."""
    from .archive_scan import game_at

    def text(x: dict[str, Any]) -> str:
        g = game_at(video_games.get(x["video_id"], []), x["start_sec"])
        return f"[{x['video']}, {x['date']}{'; ' + g['cast'] if g else ''}]\n{x['text']}"

    async def one(b: list[dict[str, Any]]) -> dict[int, tuple[float, float]]:
        state = f"ЗАДАЧА ПОИСКА: {task}\n\n" + "\n\n".join(f"=== P{i} ===\n{text(x)}" for i, x in enumerate(b))
        qs: dict[str, dict[str, Any]] = {}
        for i in range(len(b)):
            qs[f"d{i}"] = {"type": "noul", "instructions":
                           f"Does fragment P{i} itself show what the ЗАДАЧА ПОИСКА asks for (the asked event, words or moment "
                           f"happen or are told in it), not only mention the same characters or topic?"}
            qs[f"p{i}"] = {"type": "noul", "instructions":
                           f"Does fragment P{i} give at least a partial, indirect or retold answer to the ЗАДАЧА ПОИСКА?"}
        got = await llm.decision_evaluate(state, qs, session_key="archive_decision", timeout=15.0, allow_fallback=True)
        ans = got.get("answers") or {}
        out: dict[int, tuple[float, float]] = {}
        for i, x in enumerate(b):
            d, p = ans.get(f"d{i}"), ans.get(f"p{i}")
            if isinstance(d, dict) and d.get("noul") is not None:
                pd = float(d["noul"])
                pp = float(p["noul"]) if isinstance(p, dict) and p.get("noul") is not None else pd
                out[x["id"]] = (pd, max(pd, pp))
        return out

    sem = asyncio.Semaphore(2)

    async def one_lim(b: list[dict[str, Any]]) -> dict[int, tuple[float, float]]:
        async with sem:
            return await one(b)

    got = await asyncio.gather(*(one_lim(items[i:i + 10]) for i in range(0, len(items), 10)), return_exceptions=True)
    return {k: v for d in got if isinstance(d, dict) for k, v in d.items()}


def _full_texts(arch: "TosterArchive", ids: list[int]) -> dict[int, str]:
    if not ids:
        return {}
    with closing(arch._conn()) as conn:
        return {int(r[0]): str(r[1])[:COLLECT_TEXT] for r in conn.execute(
            f"SELECT id, text FROM passages WHERE id IN ({','.join('?' for _ in ids)})", ids)}


def _moments(found: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Places of one video closer than COLLECT_MERGE_SEC are one moment; it keeps its best-judged text."""
    out: list[dict[str, Any]] = []
    for x in sorted(found, key=lambda x: (x["video_id"], x["start_sec"])):
        last = out[-1] if out else None
        if last and last["video_id"] == x["video_id"] and x["start_sec"] - last["end_sec"] <= COLLECT_MERGE_SEC:
            last["end_sec"] = max(last["end_sec"], x["end_sec"])
            last["places"] += 1
            if x["relevance"] > last["relevance"]:
                keep = {k: last[k] for k in ("start_sec", "at", "link", "end_sec", "places")}
                last.update(x, **keep)
            continue
        out.append({**x, "places": 1})
    return out


async def _collect(ctx: Any, arch: "TosterArchive", qs: list[str], vecs: list[list[float]], who: str,
                   args: dict[str, Any], order: str, show: int) -> dict[str, Any]:
    """Every wording against the whole archive at once, then the decision model judges the candidates band by band in
    order of closeness while a band still holds an answer: «all places», not «the best few» (Embro 20.12)."""
    from .archive_games import games_by_video

    t0 = time.monotonic()
    eff_pool = max(COLLECT_POOL, min(1500, 1800 // max(1, len(qs))))
    parts = [await asyncio.to_thread(
        arch.search, q, vecs[i] if i < len(vecs) else None, speaker=who, order="relevance",
        limit=eff_pool, pool=eff_pool, **_search_kw(args)) for i, q in enumerate(qs)]
    res = parts[0]
    res["applied"]["query"] = qs if len(qs) > 1 else qs[0]
    if len(parts) > 1:
        res["all_words_by_speaker"] = [{"query": q, **x} for q, p in zip(qs, parts) for x in p.get("all_words_by_speaker") or []][:16]
    rrf: dict[int, float] = {}
    best_sim: dict[int, float] = {}
    items: dict[int, dict[str, Any]] = {}
    for part in parts:
        for rank, x in enumerate(part["results"]):
            rrf[x["id"]] = rrf.get(x["id"], 0.0) + 1.0 / (RRF_K + rank)
            if "sim" in x:
                best_sim[x["id"]] = max(best_sim.get(x["id"], -1.0), float(x["sim"]))
            items.setdefault(x["id"], x)
    # The fused rank of words and meaning over all wordings, closeness by the best wording breaks ties.
    ranked = sorted(items.values(), key=lambda x: (-rrf[x["id"]], -best_sim.get(x["id"], -1.0)))
    with closing(arch._conn()) as conn:
        games = await asyncio.to_thread(games_by_video, conn)
    task = "; ".join(qs) + (f" (персонаж: {who})" if who else "")
    score: dict[int, float] = {}
    touch: dict[int, float] = {}
    judged = 0
    per_band: list[str] = []
    empty_streak = 0
    stop = "кандидаты кончились"
    failed = False
    while judged < len(ranked):
        if judged >= COLLECT_MAX:
            stop = f"потолок {COLLECT_MAX} проверенных мест"
            break
        if time.monotonic() - t0 > COLLECT_SEC:
            stop = f"время проверки вышло ({int(COLLECT_SEC)} с)"
            break
        band = ranked[judged:judged + COLLECT_BAND]
        full = await asyncio.to_thread(_full_texts, arch, [x["id"] for x in band])
        judged_band = await _judge(ctx.llm, task, [{**x, "text": full.get(x["id"], x["text"])} for x in band], games)
        if not judged_band:
            failed = True
            stop = "модель переоценки не ответила"
            break
        score.update({k: v[0] for k, v in judged_band.items()})
        touch.update({k: v[1] for k, v in judged_band.items()})
        judged += len(band)

        hits = sum(1 for x in band if score.get(x["id"], 0.0) >= COLLECT_REL)
        weak = sum(1 for x in band if score.get(x["id"], 0.0) < COLLECT_REL and touch.get(x["id"], 0.0) >= COLLECT_REL)
        per_band.append(f"{hits}+{weak}")
        if hits == 0 and weak == 0:
            empty_streak += 1
            if judged >= 300 and empty_streak >= COLLECT_EMPTY_STOP:
                stop = f"{COLLECT_EMPTY_STOP} пустых сотен подряд"
                break
        else:
            empty_streak = 0
    gaps = [x for x in ranked[:judged] if x["id"] not in score]
    if gaps:
        gap_full = await asyncio.to_thread(_full_texts, arch, [x["id"] for x in gaps])
        retry = await _judge(ctx.llm, task, [{**x, "text": gap_full.get(x["id"], x["text"])} for x in gaps], games)
        score.update({k: v[0] for k,v in retry.items()})
        touch.update({k: v[1] for k,v in retry.items()})
        if len(score) < judged:
            stop = "часть оценок отсутствует"
    judged = len(score)
    if failed and not score:
        res["checked"] = {"candidates":len(ranked), "judged":0, "stopped":stop}
        # No judge at all: the old top by closeness, said plainly.
        res["results"] = [{k: v for k, v in x.items() if k not in ("id", "fused", "sim")} for x in ranked[:show]]
        res["note"] = ("Нет вектора запроса, возможен related по video и t. " if not vecs else "") + "переоценка недоступна: это ближайшие места по смыслу и словам, НЕ полный список"
        return {"ok": True, **res}
    for x in ranked:
        x["relevance"] = round(score.get(x["id"], 0.0), 2)
        x["touch_score"] = round(touch.get(x["id"], 0.0), 2)
    found = [x for x in ranked if x["id"] in score and score[x["id"]] >= COLLECT_REL]
    # A partial or retold answer (flirt for «love confessions», a host retelling) goes out with its quote too: the
    # model, not the threshold, decides whether it counts (M1 20.12: dates and kisses with Gemma sat in bare links).
    partial_rows = [x for x in ranked if x["id"] in score and score[x["id"]] < COLLECT_REL
                    and (touch.get(x["id"], 0.0) >= COLLECT_REL or score[x["id"]] >= COLLECT_MAYBE)]
    moments = _moments(found)
    partial = _moments(partial_rows)
    if order in ("oldest", "newest"):
        moments.sort(key=lambda x: (x["date"][6:] + x["date"][3:5] + x["date"][:2], x["start_sec"]), reverse=order == "newest")
        partial.sort(key=lambda x: (x["date"][6:] + x["date"][3:5] + x["date"][:2], x["start_sec"]), reverse=order == "newest")
    else:
        moments.sort(key=lambda x: (-x["relevance"], -x["touch_score"]))
        partial.sort(key=lambda x: (-x["touch_score"], -x["relevance"]))
    off = max(0, _safe_int(args.get("offset"), 0))
    if args.get("individual"):
        moments, partial = found, partial_rows
    page = moments
    # Everything goes out in one answer under the archive ceiling: direct hits keep generous readable quotes
    # even when there are many partial candidates; videos are ordered by strongest match score first on relevance.
    vids = len({x["video_id"] for x in page} | {x["video_id"] for x in partial})
    room = max(4000, COLLECT_ANSWER_CHARS - 120 * (len(page) + len(partial)) - 120 * vids)
    q_direct = max(140, min(750, int(room * 0.65) // max(1, len(page)))) if page else 400
    q_partial = max(80, min(380, int(room * 0.35) // max(1, len(partial)))) if partial else 200
    if not partial:
        q_direct = max(140, min(850, room // max(1, len(page))))
    elif not page:
        q_partial = max(120, min(650, room // max(1, len(partial))))

    def grouped(rows: list[dict[str, Any]], n: int, *, use_touch: bool = False) -> list[dict[str, Any]]:
        by: dict[str, dict[str, Any]] = {}
        ordered_rows = (
            sorted(rows, key=lambda x: (x["date"][6:] + x["date"][3:5] + x["date"][:2], x["start_sec"]))
            if order in ("oldest", "newest")
            else rows
        )
        for m in ordered_rows:
            v = by.setdefault(m["video_id"], {"video": m["video"], "date": m["date"], "moments": []})
            sc_val = m["touch_score"] if use_touch else m["relevance"]
            v["moments"].append({"at": m["at"], "score": sc_val, "link": m["link"], "text": str(m.get("text") or "")[:n]})
        return list(by.values())

    res["found_total"] = len(moments)
    res["videos_total"] = len({x["video_id"] for x in moments})
    res["partial_total"] = len(partial)
    def blocks(n):
        return (
            grouped(moments[off:off+n], q_direct, use_touch=False),
            grouped(partial[max(0,off-len(moments)):max(0,off+n-len(moments))], q_partial, use_touch=True),
        )
    left = len(moments) + len(partial) - off
    n = max(0,left)
    direct, indirect = blocks(n)
    while n>1 and len(json.dumps([direct,indirect],ensure_ascii=False))>COLLECT_ANSWER_CHARS:
        n = max(1,n*3//4)
        direct, indirect = blocks(n)
    res["results"] = direct[::-1] if order=="newest" else direct
    res["partial"] = indirect
    if n < left:
        res["next_offset"] = off+n
    if len(moments) > 1 or (len(moments) <= 2 and len(partial) >= 3):
        res["candidates_note"] = (
            f"Найдено {len(moments)} прямых и {len(partial)} частичных кандидатов (отсортированы по силе совпадения score). "
            "Не своди ответ к одному случайному выпуску: проверь и перечисли ВСЕ реально подходящие варианты со ссылками."
        )
    res["checked"] = {"candidates": len(ranked), "judged": judged, "stopped": stop, "seconds": round(time.monotonic() - t0, 1),
                      "found_per_100": " ".join(per_band)}
    res["matched_by"] = [*res.get("matched_by", []), "judged"]
    res["checked"].update(vector_queries=len(vecs), wordings=len(qs), scope="кандидаты, не все стенограммы",
                          direct_passages=len(found), partial_passages=len(partial_rows))
    if judged < len(ranked):
        res["note"] = f"проверено {judged} из {len(ranked)} кандидатов ({stop}); для полного чтения есть scan"
    if not vecs:
        res["note"] = (res.get("note", "") + "; " if res.get("note") else "") + "поиск по смыслу недоступен, искал только по словам"
    if moments:
        res.pop("hint", None)
    return {"ok": True, **res}


async def exec_toster_archive(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    out = await _execute(ctx,args)
    action = str(args.get("action") or "search").strip().lower()
    if out.get("ok") and action in ("videos", "games", "find", "scan", "search"):
        from .archive_pending import pending
        arch = TosterArchive.get(str(ctx.settings.toster_archive_db))
        snapshot = await asyncio.to_thread(pending,arch,query=str(args.get("query") or "") if action == "find" else "",
                                           video=str(args.get("video") or ""), limit=3, date_from=str(args.get("date_from") or ""),
                                           date_to=str(args.get("date_to") or ""))
        if snapshot:
            out["pending"] = snapshot
    return out


async def _execute(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    settings = ctx.settings
    extra_chats = ""
    if getattr(ctx, "db", None) is not None and hasattr(ctx.db, "get_setting"):
        try:
            extra_chats = str(await ctx.db.get_setting("toster_archive_chats", "") or "")
        except Exception:
            extra_chats = ""
    if not chat_allowed(settings, int(ctx.chat_id), extra_chats=extra_chats):
        return {"ok": False, "error": "архив Тостера доступен только в чатах фандома ТостерСкрипт"}
    arch = TosterArchive.get(str(getattr(settings, "toster_archive_db", "")))
    if not arch.available():
        return {"ok": False, "error": "архив Тостера сейчас недоступен (файл базы не найден)"}
    action = str(args.get("action") or "search").strip().lower()
    order = str(args.get("order") or "").strip().lower()
    try:
        if action == "pending":
            from .archive_pending import pending
            out = await asyncio.to_thread(pending, arch, query=str(args.get("query") or ""),
                        **_search_kw(args), offset=_safe_int(args.get("offset"),0),limit=_safe_int(args.get("limit"),25))
            return {"ok": not bool(out.get("warning")), "catalog":[], **out}
        if action == "related":
            out = await asyncio.to_thread(arch.related, str(args.get("video") or ""), args.get("t") or 0,
                   speaker=str(args.get("speaker") or ""), date_from=str(args.get("date_from") or ""),
                   date_to=str(args.get("date_to") or ""), offset=_safe_int(args.get("offset"),0),
                   limit=_safe_int(args.get("limit"),40))
            return {"ok": "error" not in out, **out}
        if action == "compare":
            from .archive_compare import compare
            out = await asyncio.to_thread(compare, arch, **_search_kw(args), players=args.get("players"),
                                           offset=_safe_int(args.get("offset"), 0), limit=_safe_int(args.get("limit"), 50))
            ignored = [k for k, v in args.items() if k not in out.get("applied", {}) and v and k != "action"]
            return {"ok": "error" not in out, **({"ignored": ignored} if ignored else {}), **out}
        if action == "games":
            from .archive_games import query_games
            _pw = args.get("player_won")
            _sv = args.get("survived")
            filters = dict(
                **_search_kw(args),
                role=str(args.get("role") or "").strip().lower(),
                team=str(args.get("team") or "").strip().lower(),
                winner=str(args.get("winner") or "").strip().lower(),
                player_won=(bool(_pw) if isinstance(_pw, bool) else None),
                survived=(bool(_sv) if isinstance(_sv, bool) else None),
                tie=bool(args.get("tie")), nominated_min=_safe_int(args.get("nominated_min"), 0),
            )
            speaker = str(args.get("speaker") or "").strip()
            out = await asyncio.to_thread(
                query_games, arch, player=speaker, **filters, order=order or "newest",
                offset=max(0, _safe_int(args.get("offset"), 0)), limit=_safe_int(args.get("limit"), 200))
            if "games" in out:
                out = {"applied": {"action": "games", "speaker": speaker, **filters}, **_unused_text(args), **out}
                count = len(out["games"])
                off = max(0,_safe_int(args.get("offset"),0))
                while len(out["games"])>1 and len(json.dumps(out,ensure_ascii=False))>120000:
                    del out["games"][len(out["games"])*4//5:]
                if len(out["games"])<count:
                    out.update(has_more=True,next_offset=off+len(out["games"]),
                               shown=f"{off+1}–{off+len(out['games'])} из {out['found']}")
            return {"ok": not bool(out.get("error")), **out}
        if action == "scan":
            from .archive_scan import run as _scan
            qs = _queries(args)
            if not qs:
                return {"ok": False, "error": "scan: в query нужен вопрос полным предложением"}
            if ctx.llm is None:
                return {"ok": False, "error": "scan: модель чтения недоступна"}
            task = qs[0] + (f" (персонаж: {args['speaker']})" if args.get("speaker") else "")
            out = await _scan(arch, ctx.llm, task, queries=qs[1:], video=str(args.get("video") or ""),
                              date_from=str(args.get("date_from") or ""), date_to=str(args.get("date_to") or ""),
                              offset=_safe_int(args.get("offset"), 0), root=str(Path(settings.cache_dir) / "archive_scans"))
            is_ok = (out.get("ok") is not False) and (out.get("state") != "failed") and not (
                bool(out.get("error")) and not int((out.get("coverage") or {}).get("videos_read_whole") or 0)
            )
            return {"ok": bool(is_ok), **out}
        if action == "events":
            out = await asyncio.to_thread(arch.events, args.get("queries") or [args.get("query") or ""],
                video=str(args.get("video") or ""), speaker=str(args.get("speaker") or ""),
                date_from=str(args.get("date_from") or ""), date_to=str(args.get("date_to") or ""),
                offset=_safe_int(args.get("offset"), 0), limit=_safe_int(args.get("limit"), 12))
            return {"ok": not bool(out.get("error")), **out}
        if action == "videos":
            return {"ok": True, **_unused_text(args), **await asyncio.to_thread(
                arch.videos, video=str(args.get("video") or ""), date_from=str(args.get("date_from") or ""),
                date_to=str(args.get("date_to") or ""), order=order or "newest",
                offset=_safe_int(args.get("offset"), 0), limit=_safe_int(args.get("limit"), 200))}
        if action == "read":
            out = await asyncio.to_thread(arch.read, video=str(args.get("video") or ""), t=args.get("t") or 0)
            return {"ok": not bool(out.get("error")), **out}
        if action == "words":
            out = await asyncio.to_thread(
                arch.words, str(args.get("query") or ""), speaker=str(args.get("speaker") or "").strip(),
                video=str(args.get("video") or ""), date_from=str(args.get("date_from") or ""),
                date_to=str(args.get("date_to") or ""), limit=_safe_int(args.get("limit"), 5))
            return {"ok": not bool(out.get("error")), **out}
        if action == "schema":
            return {"ok": True, **await asyncio.to_thread(arch.schema)}
        if action == "sql":
            raw_params = args.get("params")
            out = await asyncio.to_thread(
                arch.sql, str(args.get("sql") or args.get("query") or ""),
                list(raw_params) if isinstance(raw_params, (list, tuple)) else [], _safe_int(args.get("limit"), 50))
            return {"ok": not bool(out.get("error")), **out}
        if action == "mashup":
            return {"ok": False, "error": "внутри python_repl вызывай fetch_archive_words(...) + build_sentence_mashup(...) напрямую"}
        if action == "find":
            from .archive_find import find as _find
            qs = [q[:200] for q in _queries(args)] or [""]
            fvecs = await _vectors(ctx, qs) if bool(args.get("meaning", True)) else []
            has_explicit_lim = args.get("limit") is not None and _safe_int(args.get("limit"), 0) > 0
            if len(qs) > 1 and has_explicit_lim:
                per_q_show = max(8, _safe_int(args.get("limit"), 40) // len(qs))
            else:
                per_q_show = max(40, _safe_int(args.get("limit"), 250 * len(qs)) // len(qs))
            found = [await asyncio.to_thread(
                _find, arch, q, fvecs[i] if i < len(fvecs) else None, speaker=str(args.get("speaker") or "").strip(),
                video=str(args.get("video") or ""), date_from=str(args.get("date_from") or ""),
                date_to=str(args.get("date_to") or ""), exact_only=bool(args.get("exact_only", False)),
                offset=_safe_int(args.get("offset"), 0), show=per_q_show,
                link_fn=_link, clock_fn=_clock, date_fn=_date_h) for i, q in enumerate(qs)]
            # Keep JSON valid and prevent multi-query batch bloat from flooding LLM context. Each query retains its own continuation.
            batch_char_cap = 60000 if len(found) > 1 else 120000
            for f in found:
                rows = f.get("rows") or []
                off = max(0,_safe_int(args.get("offset"),0))
                n = len(rows)
                while len(rows)>1 and len(json.dumps(f, ensure_ascii=False))>batch_char_cap//len(found):
                    del rows[len(rows)*4//5:]
                if len(rows)<n:
                    f.update(next_offset=off+len(rows),next=f"следующие строки: offset={off+len(rows)}",
                             shown=f"{off+1}-{off+len(rows)} из {f['total_lines']}")
            if len(found) == 1:
                return {"ok": not bool(found[0].get("error")), **found[0]}
            # 20.12 replay #3068: two exact «нахуй» sat inside the 6th of 8 blocks and the answer said «почти не нашлось».
            # A short table up front keeps every hit in sight before the rows.
            totals = []
            for q, f in zip(qs, found):
                forms = f.get("forms_found") or []
                totals.append({"query": q, "lines": int(f.get("total_lines") or 0),
                               "exact": int(f.get("exact_lines") or 0), "literal_occurrences": int(f.get("exact_occurrences") or 0),
                               "other_forms_check_each": [f"{x['form']} ({x['kind']}) ×{x['lines']}" for x in forms
                                                          if x.get("kind") != "exact"][:6]})
            return {"ok": any(not f.get("error") for f in found), "totals": totals,
                    "by_query": [{"query": q, **f} for q, f in zip(qs, found)]}
        qs = [q[:300] for q in _queries(args)]
        who = str(args.get("speaker") or "").strip()
        if not qs and not who:
            return {"ok": False, "error": "search: нужен query (или queries), либо хотя бы speaker"}
        vecs = await _vectors(ctx, qs)
        show = max(1, min(SEARCH_SHOW, _safe_int(args.get("limit"), SEARCH_SHOW)))
        chrono = order in ("oldest", "newest")
        if chrono or not qs or ctx.llm is None:
            return await _search_top(arch, qs, vecs, who, args, order, show)
        return await _collect(ctx, arch, qs, vecs, who, args, order, show)
    except sqlite3.Error as e:
        return {"ok": False, "error": f"ошибка чтения архива: {type(e).__name__}: {str(e)[:160]}"}
