"""Google Gemini 3.8 / 3.1 Flash TTS Engine with multi-key rotation, 30 voices,
Director's Notes (Audio Profile / Scene / Style / Pace / Accent), inline audio tags
(<laugh>, <sigh>, <cough>, <gasp>, <yawn>, <breath>, <short pause>), dynamic mid-speech
emotion switching (Anti-Decay chunking), and 2-speaker multiSpeakerVoiceConfig dialogs."""
from __future__ import annotations

import asyncio
import base64
import logging
import re
import time
from typing import Any, Optional

import httpx

log = logging.getLogger("slavik.gemini_tts")

GEMINI_TTS_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
DEFAULT_TTS_MODELS: tuple[str, ...] = (
    "gemini-3.8-flash-tts",
    "gemini-3.8-flash-lite-tts",
    "gemini-3.1-flash-tts-preview",
    "gemini-2.5-flash-preview-tts",
)
TTS_PCM_RATE = 24000
TTS_CHAR_CAP = 1400

# All 30 official Gemini TTS prebuilt voices (with Russian character descriptions & search tags)
GEMINI_VOICES: list[dict[str, str]] = [
    {"name": "Puck",          "gender": "male",   "pitch": "средний",       "tone": "Upbeat",        "emoji": "🎭", "personality": "Весёлый, живой, остроумный — дефолт Славика",             "tags": "пак парень живой весёлый бодрый шутки дефолт мужской"},
    {"name": "Fenrir",        "gender": "male",   "pitch": "средне-низкий", "tone": "Excitable",     "emoji": "🐺", "personality": "Дерзкий, эмоциональный, взрывной — для стёба и драйва",   "tags": "фенрир дерзкий эмоциональный резкий драйв мужской"},
    {"name": "Charon",        "gender": "male",   "pitch": "низкий",        "tone": "Informative",   "emoji": "🚢", "personality": "Глубокий бас-диктор, спокойный и весомый — радио/новости","tags": "харон бас глубокий диктор низкий радио новости мужской"},
    {"name": "Algenib",       "gender": "male",   "pitch": "низкий",        "tone": "Gravelly",      "emoji": "🔮", "personality": "Хриплый, харизматичный, мрачноватый — нуар-детектив",     "tags": "алгениб хриплый нуар детектив брутальный низкий бас мужской"},
    {"name": "Orus",          "gender": "male",   "pitch": "средне-низкий", "tone": "Firm",          "emoji": "🌋", "personality": "Твёрдый, командный, уверенный — техлид / разбор по делу", "tags": "орус твёрдый командный строгий уверенный техлид мужской"},
    {"name": "Enceladus",     "gender": "male",   "pitch": "низкий",        "tone": "Breathy",       "emoji": "🪐", "personality": "С придыханием, интимный, ночной — для шёпота и чилла",    "tags": "энцелад шёпот придыхание чилл интимный тихий мягкий мужской"},
    {"name": "Umbriel",       "gender": "male",   "pitch": "средне-низкий", "tone": "Easy-going",    "emoji": "🌙", "personality": "Расслабленный, мягкий, свойский — для вечерних бесед",    "tags": "умбриэль расслабленный мягкий вечерний спокойный мужской"},
    {"name": "Iapetus",       "gender": "male",   "pitch": "средне-низкий", "tone": "Clear",         "emoji": "🏛️", "personality": "Чёткий, собранный, аналитический — критик / аргументы",   "tags": "япет чёткий критик деловой аналитик строгий мужской"},
    {"name": "Algieba",       "gender": "male",   "pitch": "низкий",        "tone": "Smooth",        "emoji": "💫", "personality": "Плавный, бархатный, успокаивающий — для историй",         "tags": "альгиеба плавный бархатный низкий спокойный рассказчик мужской"},
    {"name": "Alnilam",       "gender": "male",   "pitch": "средне-низкий", "tone": "Firm",          "emoji": "⚔️", "personality": "Решительный, плотный, боевой — мотивация и пафос",        "tags": "альнилам твёрдый боевой уверенный эпичный мужской"},
    {"name": "Gacrux",        "gender": "male",   "pitch": "средний",       "tone": "Mature",        "emoji": "🦉", "personality": "Зрелый, мудрый, философский — для советов и размышлений", "tags": "гакрукс зрелый мудрый взрослый философ мужской"},
    {"name": "Rasalgethi",    "gender": "male",   "pitch": "средний",       "tone": "Informative",   "emoji": "📡", "personality": "Информативный, нейтральный ведущий — факты и обзоры",     "tags": "расальгети новости нейтральный диктор ведущий мужской"},
    {"name": "Sadachbia",     "gender": "male",   "pitch": "низкий",        "tone": "Lively",        "emoji": "🔥", "personality": "Живой, динамичный, с огоньком — для жарких споров",       "tags": "садахбия живой динамичный энергичный низкий мужской"},
    {"name": "Sadaltager",    "gender": "male",   "pitch": "средний",       "tone": "Knowledgeable", "emoji": "🎓", "personality": "Экспертный, толковый, уверенный — объяснения и лекции",   "tags": "садальтагер эксперт знающий лектор учитель мужской"},
    {"name": "Zephyr",        "gender": "male",   "pitch": "яркий",         "tone": "Bright",        "emoji": "💨", "personality": "Современный, яркий, молодёжный, звонкий",                 "tags": "зефир молодой яркий современный лёгкий мужской"},
    {"name": "Zubenelgenubi", "gender": "male",   "pitch": "средне-низкий", "tone": "Casual",        "emoji": "🛋️", "personality": "Неформальный, дружеский, как свой парень на кухне",       "tags": "зубен неформальный свой парень расслабленный мужской"},
    {"name": "Kore",          "gender": "female", "pitch": "средний",       "tone": "Firm",          "emoji": "🌺", "personality": "Уверенный, сбалансированный, чёткий женский дефолт",      "tags": "коре женский девушка уверенный чёткий дефолт"},
    {"name": "Leda",          "gender": "female", "pitch": "высокий",       "tone": "Youthful",      "emoji": "🦢", "personality": "Молодой, игривый, звонкий, энергичный женский",           "tags": "леда женский девушка молодой игривый аниме звонкий высокий"},
    {"name": "Aoede",         "gender": "female", "pitch": "средний",       "tone": "Breezy",        "emoji": "🍃", "personality": "Лёгкий, воздушный, естественный разговорный женский",     "tags": "аэда аойда женский девушка лёгкий воздушный мягкий"},
    {"name": "Vindemiatrix",  "gender": "female", "pitch": "средний",       "tone": "Gentle",        "emoji": "💌", "personality": "Нежный, ласковый, тёплый — для утешения и заботы",        "tags": "виндемиатрикс женский нежный ласковый мягкий тихий"},
    {"name": "Achernar",      "gender": "female", "pitch": "высокий",       "tone": "Soft",          "emoji": "🌙", "personality": "Очень мягкий, деликатный, шелковистый женский",           "tags": "ахернар женский мягкий нежный шёпот асмр высокий"},
    {"name": "Sulafat",       "gender": "female", "pitch": "средний",       "tone": "Warm",          "emoji": "🧣", "personality": "Тёплый, уютный, душевный женский голос",                  "tags": "сулафат женский тёплый уютный заботливый"},
    {"name": "Autonoe",       "gender": "female", "pitch": "средний",       "tone": "Bright",        "emoji": "✨", "personality": "Яркий, сияющий, бодрый — для радостных новостей",         "tags": "автоноя женский яркий энергичный радостный"},
    {"name": "Laomedeia",     "gender": "female", "pitch": "высокий",       "tone": "Upbeat",        "emoji": "☀️", "personality": "Жизнерадостный, весёлый, оптимистичный женский",          "tags": "лаомедея женский весёлый жизнерадостный бодрый высокий"},
    {"name": "Callirrhoe",    "gender": "female", "pitch": "средний",       "tone": "Easy-going",    "emoji": "🌊", "personality": "Непринуждённый, расслабленный, дружеский женский",        "tags": "каллироя женский расслабленный свойский спокойный"},
    {"name": "Despina",       "gender": "female", "pitch": "средний",       "tone": "Smooth",        "emoji": "💎", "personality": "Гладкий, ровный, приятный универсальный женский",         "tags": "деспина женский гладкий ровный красивый"},
    {"name": "Erinome",       "gender": "female", "pitch": "средний",       "tone": "Clear",         "emoji": "📖", "personality": "Ясный, дикторский, разборчивый — для объяснений",         "tags": "эринома женский чёткий ясный диктор"},
    {"name": "Pulcherrima",   "gender": "female", "pitch": "средний",       "tone": "Forward",       "emoji": "⚡", "personality": "Напористый, дерзкий, прямой женский голос",               "tags": "пульхеррима женский дерзкий напористый смелый строгий"},
    {"name": "Schedar",       "gender": "female", "pitch": "средне-низкий", "tone": "Even",          "emoji": "🍁", "personality": "Ровный, глубокий, спокойный женский для долгих бесед",    "tags": "шедар женский низкий глубокий спокойный"},
    {"name": "Achird",        "gender": "female", "pitch": "средне-низкий", "tone": "Friendly",      "emoji": "🌟", "personality": "Дружелюбный, тёплый, обаятельный женский",                "tags": "ахирд женский дружелюбный тёплый приятный"},
]

GEMINI_VOICE_MAP: dict[str, dict[str, str]] = {v["name"].lower(): v for v in GEMINI_VOICES}
GEMINI_VOICE_NAMES: set[str] = set(GEMINI_VOICE_MAP.keys())

# Native Gemini 3.8 / 3.1 TTS inline sound effects (never read aloud as words!)
SOUND_TAGS: dict[str, str] = {
    "смеётся": "<laugh>", "смеется": "<laugh>", "смех": "<laugh>", "хихикает": "<laugh>",
    "усмехается": "<laugh>", "смешок": "<laugh>", "ржёт": "<laugh>", "ржет": "<laugh>",
    "laughs": "<laugh>", "laughing": "<laugh>", "laugh": "<laugh>", "chuckles": "<laugh>",
    "chuckling": "<laugh>", "giggles": "<laugh>", "giggle": "<laugh>",
    "вздыхает": "<sigh>", "вздох": "<sigh>", "sighs": "<sigh>", "sigh": "<sigh>", "sighing": "<sigh>",
    "кашляет": "<cough>", "кашель": "<cough>", "кхе": "<cough>", "coughs": "<cough>", "cough": "<cough>",
    "ахает": "<gasp>", "вскрикивает": "<gasp>", "ох": "<gasp>", "gasp": "<gasp>", "gasps": "<gasp>",
    "зевает": "<yawn>", "зевок": "<yawn>", "yawn": "<yawn>", "yawns": "<yawn>",
    "дышит": "<breath>", "вдох": "<breath>", "выдох": "<breath>", "breath": "<breath>", "inhale": "<breath>", "exhale": "<breath>",
    "пауза": "<short pause>", "молчание": "<short pause>", "pause": "<short pause>",
    "short pause": "<short pause>", "break": "<short pause>",
}

# Dynamic mid-speech emotional / delivery tags -> Director's Notes Style transitions
EMOTION_TAGS: dict[str, str] = {
    "шёпотом": "тихий заговорщический шёпот (whispering)",
    "шепотом": "тихий заговорщический шёпот (whispering)",
    "шепчет": "шёпот на выдохе (whispering)",
    "тихо": "очень тихий приглушённый голос",
    "whispers": "quiet whispering",
    "whispering": "whispering",
    "whisper": "whispering",
    "асмр": "близкий интимный АСМР шёпот прямо в микрофон (ASMR whisper)",
    "asmr": "intimate ASMR whisper close to mic",
    "громко": "громкий командный голос",
    "кричит": "эмоциональный крик (shouting)",
    "орёт": "эмоциональный крик (shouting)",
    "shouting": "shouting",
    "yelling": "shouting",
    "плачет": "дрожащий плачущий голос со слезами",
    "crying": "crying emotional tone",
    "радостно": "радостная сияющая подача, улыбка в голосе",
    "весело": "весёлый игривый тон",
    "восторженно": "восторженный бодрый тон с драйвом",
    "excited": "excited upbeat tone",
    "грустно": "печальный подавленный голос",
    "печально": "печальный задумчивый тон",
    "sad": "sad mournful tone",
    "саркастично": "едкий сарказм, язвительная насмешливая подача",
    "ехидно": "ехидная насмешливая подача",
    "иронично": "сухая ироничная подача",
    "sarcastic": "sarcastic mocking tone",
    "нежно": "нежный ласковый заботливый голос",
    "ласково": "мягкая убаюкивающая подача",
    "tender": "tender affectionate tone",
    "с теплотой": "тёплый задушевный тон с улыбкой",
    "испуганно": "испуганный тревожный голос",
    "паника": "панический сбивчивый тон",
    "panicked": "panicked trembling tone",
    "серьёзно": "строгий серьёзный тон",
    "серьезно": "строгий серьёзный тон",
    "строго": "строгий требовательный тон",
    "serious": "serious firm tone",
    "устало": "уставший сонный голос",
    "сонно": "сонный засыпающий голос",
    "tired": "tired sleepy tone",
    "драматично": "театральный драматичный тон, как в кинотрейлере",
    "эпично": "эпичная кинематографичная подача с нагнетанием",
    "заговорщически": "заговорщический полушёпот с интригой",
    "быстро": "быстрый энергичный темп речи",
    "медленно": "медленный размеренный темп речи",
    "зло": "раздражённый резкий сердитый тон",
    "angry": "angry intense tone",
}


def is_gemini_voice(name: str) -> bool:
    return bool(name and name.strip().lower() in GEMINI_VOICE_NAMES)


def resolve_gemini_voice(query: str, default: str = "Puck") -> dict[str, str]:
    """Resolve an exact voice name (case-insensitive) OR match Russian/English style/gender description."""
    q = (query or "").strip()
    if not q:
        return GEMINI_VOICE_MAP.get(default.lower(), GEMINI_VOICES[0])
    low = q.lower()
    if low in GEMINI_VOICE_MAP:
        return GEMINI_VOICE_MAP[low]

    # Exact substring match on voice name
    for v in GEMINI_VOICES:
        if v["name"].lower() in low:
            return v

    # Smart Russian/English semantic matching by gender + vibe (word boundaries prevent 'female' matching 'male'!)
    wants_female = bool(re.search(r"(?:женск|девуш|девоч|тян|дама|подруг|\bfemale\b|\bwoman\b|\bgirl\b)", low))
    wants_male = bool(re.search(r"(?:мужск|парен|мужик|чувак|мальч|\bmale\b|\bman\b|\bguy\b|\bboy\b)", low))
    pool = GEMINI_VOICES
    if wants_female and not wants_male:
        pool = [v for v in GEMINI_VOICES if v["gender"] == "female"]
    elif wants_male and not wants_female:
        pool = [v for v in GEMINI_VOICES if v["gender"] == "male"]

    toks = [t for t in re.findall(r"[а-яёa-z0-9]{3,}", low) if t not in ("голос", "голосом", "скажи", "говори", "теперь", "смени", "voice")]
    best_v: Optional[dict[str, str]] = None
    best_score = 0
    for v in pool:
        hay = f"{v['name'].lower()} {v['tone'].lower()} {v['pitch'].lower()} {v['personality'].lower()} {v['tags'].lower()}"
        sc = 0
        for tk in toks:
            stem = tk[:5] if len(tk) >= 6 else tk
            if tk in hay:
                sc += 3
            elif stem in hay:
                sc += 2
        if sc > best_score:
            best_score = sc
            best_v = v
    if best_v and best_score > 0:
        return best_v
    if wants_female and not wants_male:
        return GEMINI_VOICE_MAP["kore"]
    if wants_male and not wants_female:
        return GEMINI_VOICE_MAP["puck"]
    return GEMINI_VOICE_MAP.get(default.lower(), GEMINI_VOICES[0])


def search_gemini_voices(query: str = "", limit: int = 12) -> list[dict[str, str]]:
    """Search 30 Gemini TTS voices by name, gender, pitch, or Russian vibe description."""
    q = (query or "").strip().lower()
    if not q or q in ("all", "все", "список", "list"):
        return GEMINI_VOICES[:limit]
    wants_female = bool(re.search(r"(?:женск|девуш|девоч|\bfemale\b|\bwoman\b|\bgirl\b)", q))
    wants_male = bool(re.search(r"(?:мужск|парен|мужик|\bmale\b|\bman\b|\bguy\b|\bboy\b)", q))
    toks = [t for t in re.findall(r"[а-яёa-z0-9]{2,}", q)]
    scored: list[tuple[int, dict[str, str]]] = []
    for v in GEMINI_VOICES:
        if wants_female and not wants_male and v["gender"] != "female":
            continue
        if wants_male and not wants_female and v["gender"] != "male":
            continue
        hay = f"{v['name'].lower()} {v['tone'].lower()} {v['pitch'].lower()} {v['personality'].lower()} {v['tags'].lower()}"
        sc = 1 if (wants_female or wants_male) else 0
        for tk in toks:
            stem = tk[:5] if len(tk) >= 6 else tk
            if tk == v["name"].lower():
                sc += 20
            elif tk in hay:
                sc += 4
            elif stem in hay:
                sc += 2
        if sc > 0:
            scored.append((sc, v))
    scored.sort(key=lambda x: (-x[0], x[1]["name"]))
    return [v for _, v in scored[:limit]] or GEMINI_VOICES[:limit]


def _split_long_sentence_chunks(text: str, max_chars: int = 350) -> list[str]:
    """Split long speech on sentence boundaries so Director's Notes stay fresh (Anti-Decay)."""
    if len(text) <= max_chars:
        return [text]
    sentences = re.split(r"([.!?]+(?:\s+|$))", text)
    chunks: list[str] = []
    curr: list[str] = []
    curr_len = 0
    i = 0
    while i < len(sentences):
        s = sentences[i]
        if i + 1 < len(sentences) and re.match(r"^[.!?]+\s*$", sentences[i + 1]):
            s += sentences[i + 1]
            i += 1
        s = s.strip()
        if not s:
            i += 1
            continue
        if curr_len + len(s) > max_chars and curr:
            chunks.append(" ".join(curr))
            curr = [s]
            curr_len = len(s)
        else:
            curr.append(s)
            curr_len += len(s)
        i += 1
    if curr:
        chunks.append(" ".join(curr))
    return chunks or [text]


def build_gemini_tts_parts(
    text: str,
    *,
    voice: str = "Puck",
    style: str = "",
    scene: str = "",
    pace: str = "",
    accent: str = "",
) -> tuple[str, list[dict[str, str]], str]:
    """Build official Gemini Flash TTS structured prompt parts:
    # AUDIO PROFILE / ## THE SCENE / ### DIRECTOR'S NOTES (Style, Pace, Accent) / #### TRANSCRIPT
    with inline sound tags (<laugh>, <sigh>, <cough>, <gasp>, <yawn>, <breath>, <short pause>)
    and dynamic mid-speech emotion shifts ([шёпотом], [саркастично], [радостно]...)."""
    raw = (text or "").strip()
    raw = re.sub(r"[*_`~|]+", " ", raw).strip()
    if len(raw) > TTS_CHAR_CAP:
        raw = raw[:TTS_CHAR_CAP].rsplit(" ", 1)[0].rstrip() + "…"

    cur_voice = resolve_gemini_voice(voice)["name"]
    base_style = (style or "").strip()
    cur_scene = (scene or "").strip()
    cur_pace = (pace or "").strip()
    cur_accent = (accent or "").strip()

    # Parse optional leading inline directives like [Voice: Charon] [Style: нуар] [Pace: медленно]
    while True:
        m_dir = re.match(
            r"^\s*[\(\[]\s*(подача|стиль|style|голос|voice|scene|сцена|pace|темп|accent|акцент)\s*[:=]\s*([^\]\)]+)[\)\]]\s*",
            raw,
            re.I,
        )
        if not m_dir:
            break
        k = m_dir.group(1).lower()
        v = m_dir.group(2).strip()
        if k in ("голос", "voice"):
            cur_voice = resolve_gemini_voice(v, default=cur_voice)["name"]
        elif k in ("подача", "стиль", "style"):
            base_style = v
        elif k in ("scene", "сцена"):
            cur_scene = v
        elif k in ("pace", "темп"):
            cur_pace = v
        elif k in ("accent", "акцент"):
            cur_accent = v
        raw = raw[m_dir.end() :].strip()

    # Tokenize [tags] / (tags) for sound effects and dynamic mid-speech emotions
    tokens = re.split(r"(\[[^\]]{1,50}\]|\([^)]{2,40}\))", raw)
    segments: list[tuple[str, str]] = []
    cur_emotion = ""
    buf: list[str] = []

    for tok in tokens:
        t_clean = tok.strip()
        if not t_clean:
            continue
        m_tag = re.match(r"^[\[\(](.+)[\]\)]$", t_clean)
        if m_tag:
            t_low = m_tag.group(1).strip().lower()
            if t_low in SOUND_TAGS:
                buf.append(f" {SOUND_TAGS[t_low]} ")
                continue
            found_em: Optional[str] = None
            for ek, ev in EMOTION_TAGS.items():
                if t_low == ek or t_low.startswith(ek + " "):
                    found_em = ev
                    break
            if found_em:
                joined_b = " ".join(buf).strip()
                if joined_b:
                    segments.append((cur_emotion, joined_b))
                    buf = []
                cur_emotion = found_em
                continue
            # Keep ordinary parenthetical speech (not a known tag), drop unknown bracket directives
            if t_clean.startswith("("):
                buf.append(t_clean)
            continue
        buf.append(tok)

    tail = " ".join(buf).strip()
    if tail:
        segments.append((cur_emotion, tail))
    if not segments:
        segments = [("", raw)]

    final_parts: list[dict[str, str]] = []
    plain_transcripts: list[str] = []

    for seg_em, seg_txt in segments:
        clean_seg = re.sub(r"\s+", " ", seg_txt).strip()
        if not clean_seg:
            continue
        for chunk in _split_long_sentence_chunks(clean_seg, max_chars=350):
            chunk = chunk.strip()
            if not chunk:
                continue
            plain_transcripts.append(chunk)
            styles: list[str] = []
            if base_style:
                styles.append(base_style)
            if seg_em and seg_em not in styles:
                styles.append(seg_em)

            is_whisper = any(
                w in s.lower() for s in styles for w in ("whisper", "шёпот", "шепот", "асмр", "asmr")
            )
            if is_whisper:
                styles.append("Continuous close-mic whisper. Keep volume soft throughout.")

            p_lines = [f"# AUDIO PROFILE: {cur_voice}"]
            if cur_scene:
                p_lines.append(f"## THE SCENE: {cur_scene}")
            notes: list[str] = []
            if styles:
                notes.append(f"Style: {'; '.join(styles)}")
            if cur_pace:
                notes.append(f"Pace: {cur_pace}")
            elif is_whisper:
                notes.append("Pace: Slow, intimate, smooth")
            if cur_accent:
                notes.append(f"Accent: {cur_accent}")
            if notes:
                p_lines.append("### DIRECTOR'S NOTES\n" + "\n".join(notes))
            p_lines.append(f"#### TRANSCRIPT\n{chunk}")
            final_parts.append({"text": "\n".join(p_lines)})

    return cur_voice, final_parts, " ".join(plain_transcripts).strip()


class SafetyBlockedError(RuntimeError):
    """Raised when Gemini TTS refuses content for safety/prohibited reasons (never retry across keys)."""


class GeminiTTSClient:
    """Multi-key round-robin Gemini Flash TTS client with model fallback & OGG/Opus transcoding."""

    def __init__(
        self,
        api_keys: list[str] | tuple[str, ...],
        http_client: httpx.AsyncClient,
        models: tuple[str, ...] = DEFAULT_TTS_MODELS,
    ):
        self.keys: list[str] = [k.strip() for k in api_keys if k and k.strip()]
        self._http = http_client
        self.models: tuple[str, ...] = tuple(m for m in models if m) or DEFAULT_TTS_MODELS
        self._idx = 0
        # Keyed by (key_idx, model) so quota on one TTS model never blocks fallback models
        self._cooldown_until: dict[tuple[int, str], float] = {}
        self._bad_key_until: dict[int, float] = {}

    @property
    def available(self) -> bool:
        return bool(self.keys)

    def _pick_key_index(self, model: str = "") -> Optional[int]:
        if not self.keys:
            return None
        now = time.monotonic()
        n = len(self.keys)
        for _ in range(n):
            idx = self._idx % n
            self._idx = (self._idx + 1) % n
            cd = max(self._bad_key_until.get(idx, 0.0), self._cooldown_until.get((idx, model), 0.0))
            if now >= cd:
                return idx
        # All on cooldown -> pick the one whose cooldown expires soonest
        best_idx = min(
            range(n),
            key=lambda i: max(self._bad_key_until.get(i, 0.0), self._cooldown_until.get((i, model), 0.0)),
        )
        self._idx = (best_idx + 1) % n
        return best_idx

    @staticmethod
    def _classify_err(status: int, body: str) -> str:
        low = (body or "").lower()
        if status in (401, 403) or "api key not valid" in low or "invalid_argument" in low and "key" in low:
            return "bad_key"
        if status == 429 or "quota" in low or "resource_exhausted" in low or "rate limit" in low:
            return "quota"
        if status in (500, 502, 503, 504) or "unavailable" in low or "overloaded" in low:
            return "transient"
        if "prohibited" in low or "safety" in low:
            return "prohibited"
        return "other"

    async def _raw_to_ogg_opus(self, raw: bytes) -> bytes:
        is_wav = raw.startswith(b"RIFF")
        cmd = (
            [
                "ffmpeg", "-y", "-i", "pipe:0",
                "-ar", "48000", "-ac", "1", "-c:a", "libopus", "-b:a", "36k", "-vbr", "on",
                "-application", "audio", "-f", "ogg", "pipe:1",
            ]
            if is_wav
            else [
                "ffmpeg", "-y", "-f", "s16le", "-ar", str(TTS_PCM_RATE), "-ac", "1", "-i", "pipe:0",
                "-ar", "48000", "-ac", "1", "-c:a", "libopus", "-b:a", "36k", "-vbr", "on",
                "-application", "audio", "-f", "ogg", "pipe:1",
            ]
        )
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            ogg, _ = await asyncio.wait_for(proc.communicate(input=raw), timeout=45.0)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise RuntimeError("ffmpeg timeout при кодировании Gemini TTS")
        if not ogg or len(ogg) < 200:
            raise RuntimeError("ffmpeg не вернул валидный OGG/Opus")
        return ogg

    async def synthesize_ogg(
        self,
        text: str,
        *,
        voice: str = "Puck",
        style: str = "",
        scene: str = "",
        pace: str = "",
        accent: str = "",
        speakers: Optional[list[dict[str, str]]] = None,
    ) -> tuple[bytes, str, str]:
        """Synthesize Telegram OGG/Opus voice using Gemini TTS key rotation + model cascade.
        Returns (ogg_bytes, resolved_voice_label, used_model)."""
        if not self.keys:
            raise RuntimeError("Нет доступных Google GenAI API ключей для Gemini TTS")

        speech_cfg: dict[str, Any]
        if speakers and isinstance(speakers, list) and len(speakers) == 2:
            # Official Gemini TTS multi-speaker dialogue (2 speakers!)
            sp_cfgs = []
            sp_names = []
            for sp in speakers[:2]:
                sn = str(sp.get("name") or "").strip()[:40] or f"Speaker{len(sp_cfgs)+1}"
                sv = resolve_gemini_voice(str(sp.get("voice") or "Puck"))["name"]
                sp_cfgs.append({
                    "speaker": sn,
                    "voiceConfig": {"prebuiltVoiceConfig": {"voiceName": sv}},
                })
                sp_names.append(f"{sn}={sv}")
            speech_cfg = {"multiSpeakerVoiceConfig": {"speakerVoiceConfigs": sp_cfgs}}
            voice_label = "+".join(sp_names)
            dir_hdr = []
            if style:
                dir_hdr.append(f"Style: {style}")
            if scene:
                dir_hdr.append(f"Scene: {scene}")
            if pace:
                dir_hdr.append(f"Pace: {pace}")
            if accent:
                dir_hdr.append(f"Accent: {accent}")
            clean_dlg = re.sub(r"[*_`~|]+", " ", (text or "").strip())[:TTS_CHAR_CAP]
            if dir_hdr:
                parts = [{"text": "### DIRECTOR'S NOTES\n" + "\n".join(dir_hdr) + "\n#### TRANSCRIPT\n" + clean_dlg}]
            else:
                parts = [{"text": clean_dlg}]
        else:
            resolved_v, parts, _ = build_gemini_tts_parts(
                text, voice=voice, style=style, scene=scene, pace=pace, accent=accent
            )
            speech_cfg = {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": resolved_v}}}
            voice_label = resolved_v

        payload = {
            "contents": [{"parts": parts}],
            "generationConfig": {
                "responseModalities": ["AUDIO"],
                "speechConfig": speech_cfg,
            },
        }

        last_err: Optional[Exception] = None
        max_attempts_per_model = min(len(self.keys), 5)
        raw_audio: Optional[bytes] = None
        used_mdl = ""

        for mdl in self.models:
            url = GEMINI_TTS_URL.format(model=mdl)
            for _ in range(max_attempts_per_model):
                k_idx = self._pick_key_index(mdl)
                if k_idx is None:
                    break
                key = self.keys[k_idx]
                try:
                    r = await self._http.post(
                        url,
                        headers={"x-goog-api-key": key, "Content-Type": "application/json"},
                        json=payload,
                        timeout=60.0,
                    )
                    if r.status_code != 200:
                        kind = self._classify_err(r.status_code, r.text)
                        last_err = RuntimeError(f"Gemini TTS {mdl} HTTP {r.status_code}: {r.text[:160]}")
                        if kind == "bad_key":
                            self._bad_key_until[k_idx] = time.monotonic() + 3600.0
                            log.warning("Gemini TTS key#%d invalid (%d), cooling down 1h", k_idx + 1, r.status_code)
                            continue
                        if kind == "quota":
                            self._cooldown_until[(k_idx, mdl)] = time.monotonic() + 60.0
                            log.warning("Gemini TTS key#%d quota/429 on %s, rotating key", k_idx + 1, mdl)
                            continue
                        if kind == "prohibited":
                            raise SafetyBlockedError(f"Gemini TTS blocked content: {r.text[:140]}")
                        if kind == "transient":
                            await asyncio.sleep(0.8)
                            continue
                        break

                    data = r.json()
                    res_parts = (((data.get("candidates") or [{}])[0].get("content") or {}).get("parts") or [])
                    b64 = None
                    for p in res_parts:
                        inl = p.get("inlineData") or p.get("inline_data")
                        if inl and inl.get("data"):
                            b64 = inl["data"]
                            break
                    if not b64:
                        last_err = RuntimeError(f"Gemini TTS {mdl}: пустой аудио-ответ")
                        continue
                    cand_audio = base64.b64decode(b64)
                    if len(cand_audio) < 400:
                        last_err = RuntimeError(f"Gemini TTS {mdl}: слишком короткое аудио ({len(cand_audio)}b)")
                        continue
                    raw_audio = cand_audio
                    used_mdl = mdl
                    break
                except SafetyBlockedError:
                    raise
                except Exception as e:
                    last_err = e
                    log.debug("Gemini TTS %s key#%d error: %s", mdl, k_idx + 1, e)
                    continue
            if raw_audio is not None:
                break

        if raw_audio is None:
            raise last_err or RuntimeError("Gemini TTS временно недоступен на всех ключах")
        # Transcode outside network retry loop so local ffmpeg failures never re-hit Gemini API
        ogg = await self._raw_to_ogg_opus(raw_audio)
        return ogg, voice_label, used_mdl
