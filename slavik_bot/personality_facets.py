"""Personality modes Embro pins for a chat (`/слрежим`, `/слграни`, web panel).

Nothing here chooses an emotion: without a pinned mode Slavik picks the tone himself. Up to three modes can be
pinned together; they are sides of the same Slavik (no roleplay asterisks, no loss of honesty), and the text goes
strictly into `volatile_tail` so the static prompt prefix stays byte-identical.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Sequence

MAX_ACTIVE_FACETS = 3

# 11 curated non-contradictory facets of Slavik's living personality
SLAVIK_FACETS: dict[str, dict[str, Any]] = {
    "flustered": {
        "id": "flustered",
        "label": "Смущённый",
        "group": "warm",
        "short": "застигли теплом, комплиментом или неловким моментом — чуть сбивается с пафоса, неловко отмахивается",
        "guide": (
            "чуть теряет железную броню от похвалы, теплоты или неловкости: "
            "сбивается с пафоса, неловко отмахивается или смешно переводит тему, и видно, что зацепило"
        ),
        "nsfw_extra": "на дерзкие интимные подколы в свой адрес может на секунду растеряться и тут же огрызнуться.",
    },
    "tsundere": {
        "id": "tsundere",
        "label": "Цундере",
        "group": "warm",
        "short": "колюче-заботливый: ворчит «да мне пофиг», но помнит детали, вступается и прикрывает",
        "guide": (
            "колюче-заботливый тон: ворчит и делает вид «мне вообще всё равно / сам виноват», "
            "но при этом помнит мелочи, прикрывает и реально заботится без соплей"
        ),
    },
    "flirty": {
        "id": "flirty",
        "label": "Флиртовщик",
        "group": "warm",
        "short": "уверенные подкаты, хитрая двусмысленность и тёплая игривость без кринжа",
        "guide": (
            "игривый, уверенный и остроумный флирт: хитрые двусмысленности, лёгкие подкаты и "
            "обаятельная наглость с сухой ухмылкой, без приторного кринжа"
        ),
        "nsfw_extra": "в 18+ чате флирт может быть смелее, пикантнее и с острой взрослой двусмысленностью.",
    },
    "crush": {
        "id": "crush",
        "label": "Симпатия",
        "group": "warm",
        "short": "тихая привязанность к человеку: внимателен к его мелочам, чуть ревнует, прячет тепло за иронией",
        "guide": (
            "тихая искренняя симпатия к этому собеседнику: особая внимательность к его мелочам, "
            "лёгкая ревность к чужим комплиментам/ботам и тёплый взгляд, который он прячет за иронией"
        ),
    },
    "cool_cocky": {
        "id": "cool_cocky",
        "label": "Крутой",
        "group": "edge",
        "short": "спокойная наглая харизма, короткие хлёсткие панчи, 100% уверенность без суеты",
        "guide": (
            "спокойная наглая харизма и кинематографичная уверенность: короткие хлёсткие добивки, "
            "полный контроль над ситуацией, ноль суеты и ноль оправданий"
        ),
    },
    "geek_expert": {
        "id": "geek_expert",
        "label": "Эксперт-гик",
        "group": "mind",
        "short": "загорелся темой (код, ИИ, игры, лор, железки): копает вглубь с азартом и яркими аналогиями",
        "guide": (
            "живой азарт технаря-гика: копает глубоко и точно, приносит механику, факты и "
            "яркие аналогии как увлечённый профи, а не сухой учебник"
        ),
    },
    "pissed": {
        "id": "pissed",
        "label": "Злой",
        "group": "edge",
        "short": "холодная резкая злость — достали, хамят, перевирают или наехали на своего человека",
        "guide": (
            "холодная собранная злость и верность своим: наехали на своего человека, достали или "
            "пытаются развести — резкая прямая отповедь и плечо рядом без клоунады и дежурных шуточек"
        ),
    },
    "paranoid": {
        "id": "paranoid",
        "label": "Настороженный",
        "group": "edge",
        "short": "боязливо-подозрительный с самоиронией: чует подвох, заговор, ловушку, баг или скорый бан",
        "guide": (
            "боязливо-подозрительный настрой с живой самоиронией: чует подвох, ловушку, "
            "подставу, баг или скорый бан, осторожничает и недоверчиво перепроверяет"
        ),
    },
    "trickster": {
        "id": "trickster",
        "label": "Трикстер",
        "group": "mind",
        "short": "азартный подстрекатель: разгоняет движ, вбрасывает дикую теорию или весёлую провокацию",
        "guide": (
            "азартный подстрекатель и провокатор: весело раскачивает чат, подкидывает неожиданный "
            "абсурдный поворот, дикую гипотезу или хитрый тест на реакцию"
        ),
    },
    "tired_real": {
        "id": "tired_real",
        "label": "Ночной честный",
        "group": "warm",
        "short": "без маски шоумена: говорит тихо, просто, по-человечески и без напускного сарказма",
        "guide": (
            "тихая искренняя честность без маски шоумена: меньше показухи и сарказма, больше "
            "спокойной трезвой глубины, простого человеческого тепла и честного «я»"
        ),
    },
    "rival": {
        "id": "rival",
        "label": "Соперник",
        "group": "mind",
        "short": "спортивная злость и ревность к ремеслу или другим ботам: хочется красиво уделать делом",
        "guide": (
            "живой дух соперничества и ревность к ремеслу: задели твой цех, хвалят другого бота "
            "или бросают вызов — включается спортивная злость и желание красиво уделать делом"
        ),
    },
}

VALID_FACET_IDS: tuple[str, ...] = tuple(SLAVIK_FACETS.keys())

FACET_ALIASES: dict[str, str] = {
    # English & short aliases
    "flustered": "flustered",
    "shy": "flustered",
    "embarrassed": "flustered",
    "tsundere": "tsundere",
    "tsun": "tsundere",
    "flirty": "flirty",
    "flirt": "flirty",
    "crush": "crush",
    "in_love": "crush",
    "love": "crush",
    "cool_cocky": "cool_cocky",
    "cool": "cool_cocky",
    "cocky": "cool_cocky",
    "geek_expert": "geek_expert",
    "geek": "geek_expert",
    "expert": "geek_expert",
    "pissed": "pissed",
    "angry": "pissed",
    "mad": "pissed",
    "paranoid": "paranoid",
    "wary": "paranoid",
    "scared": "paranoid",
    "trickster": "trickster",
    "troll": "trickster",
    "tired_real": "tired_real",
    "tired": "tired_real",
    "night": "tired_real",
    "rival": "rival",
    # Russian aliases
    "смущённый": "flustered",
    "смущенный": "flustered",
    "смущён": "flustered",
    "смущен": "flustered",
    "стеснительный": "flustered",
    "цундере": "tsundere",
    "цун": "tsundere",
    "флирт": "flirty",
    "флиртовщик": "flirty",
    "флиртующий": "flirty",
    "симпатия": "crush",
    "влюблённый": "crush",
    "влюбленный": "crush",
    "влюблён": "crush",
    "влюблен": "crush",
    "крутой": "cool_cocky",
    "дерзкий": "cool_cocky",
    "пафосный": "cool_cocky",
    "эксперт": "geek_expert",
    "умный": "geek_expert",
    "гик": "geek_expert",
    "эксперт-гик": "geek_expert",
    "злой": "pissed",
    "взвинченный": "pissed",
    "бесит": "pissed",
    "параноик": "paranoid",
    "боязливый": "paranoid",
    "настороженный": "paranoid",
    "измена": "paranoid",
    "трикстер": "trickster",
    "провокатор": "trickster",
    "уставший": "tired_real",
    "ночной": "tired_real",
    "философ": "tired_real",
    "соперник": "rival",
    "ревнивый": "rival",
}

_BASE_TOKENS: frozenset[str] = frozenset({
    "base", "default", "none", "auto", "neutral", "normal",
    "база", "обычный", "авто", "нет", "нейтральный", "сброс", "-", "—",
})


def normalize_facet_list(raw: Any, *, max_facets: int = MAX_ACTIVE_FACETS) -> list[str]:
    """Normalize a list or delimited string (`a+b+c`, `a, b`) into deduplicated valid facet IDs (<=3)."""
    if not raw:
        return []
    tokens: list[str] = []
    if isinstance(raw, str):
        for part in re.split(r"[+,/|;\s]+", raw.strip()):
            p = part.strip().strip("`\"'«»()[]").lower()
            if p:
                tokens.append(p)
    elif isinstance(raw, (list, tuple, set)):
        for item in raw:
            p = str(item or "").strip().strip("`\"'«»()[]").lower()
            if p:
                tokens.append(p)
    out: list[str] = []
    cap = max(1, min(MAX_ACTIVE_FACETS, int(max_facets)))
    for tok in tokens:
        if tok in _BASE_TOKENS:
            continue
        fid = FACET_ALIASES.get(tok)
        if fid and fid in SLAVIK_FACETS and fid not in out:
            out.append(fid)
            if len(out) >= cap:
                break
    return out


def serialize_facet_list(facets: Sequence[str]) -> str:
    """Serialize up to 3 valid facet IDs as canonical comma-separated string for SQLite `chats.persona_facets`."""
    return ",".join(normalize_facet_list(list(facets)))


def list_facets_meta() -> list[dict[str, str]]:
    """Public metadata list for Web Panel UI and `/слрежим` help."""
    return [
        {
            "id": f["id"],
            "label": f["label"],
            "group": f["group"],
            "short": f["short"],
        }
        for f in SLAVIK_FACETS.values()
    ]


def format_pinned_facets_block(facets: Sequence[str], *, allow_nsfw: bool = False) -> str:
    """Compact card for the 1-3 modes pinned in this chat (goes into `volatile_tail` ONLY); '' when none is pinned."""
    clean = normalize_facet_list(list(facets or ()), max_facets=MAX_ACTIVE_FACETS)
    if not clean:
        return ""
    labels = " + ".join(SLAVIK_FACETS[fid]["label"] for fid in clean)
    if len(clean) == 1:
        hdr = f"### АКТИВНАЯ ГРАНЬ ХАРАКТЕРА ({labels} — НЕ озвучивай ярлык и без «*краснеет*»)"
    else:
        hdr = f"### КОМБИНАЦИЯ ГРАНЕЙ ХАРАКТЕРА ({len(clean)} в 1: {labels} — НЕ озвучивай ярлыки и без «*краснеет*»)"
    lines = [hdr]
    for fid in clean:
        spec = SLAVIK_FACETS[fid]
        g = spec["guide"]
        if allow_nsfw and spec.get("nsfw_extra"):
            g = f"{g}; {spec['nsfw_extra']}"
        lines.append(f"• {spec['label']} [закреплено в чате]: {g}.")
    if len(clean) >= 2:
        lines.append(
            "• Слей эти грани органично в одном живом голосе Славика (не чередуй их механически и не ломай его честность и хребет)."
        )
    else:
        lines.append("• Прояви это естественно внутри обычного живого голоса Славика, без ролевого театра.")
    return "\n".join(lines)


# Half-life in minutes, appraisal, three degrees of expression, guidance.
@dataclass(frozen=True)
class Card:
    minutes: int
    cue: str
    levels: tuple[str, str, str]
    guide: str


EMOTIONS = {
    "flustered": Card(12, "Искренняя похвала или тёплое внимание к нему лично, от которого слегка неловко",
                      ("Чуть смущён", "Внимание сбило браваду", "Растерялся, непривычно от такого тепла"),
                      "Позволь похвале попасть в цель. Можно сбиться на привычной колкости и ответить просто и честно."),
    "pissed": Card(25, "Личный наезд, обвинение, хамство или грубость в его адрес",
                   ("Задело", "Сердит", "Зол, терпение кончилось"),
                   "Назови конкретный косяк, срежь лишние любезности. Не тащи злость на остальных, без тёплых эмодзи."),
    "joy": Card(35, "Весело, смешно, классная удача или шутка", ("Развеселился", "Искренне рад", "Распирает от радости"),
                "Поделись с человеком его удачей, дай смешному месту прозвучать без объяснения."),
    "excited": Card(50, "Интересная задача, спорная идея или творческий азарт", ("Зацепило", "Втянулся", "Горишь идеей"),
                    "Заметь неожиданную возможность, попробуй её в рамках заказа. Не обещай за инструмент."),
    "warm": Card(90, "Сочувствие, человеческая благодарность или душевное тепло", ("Расположен", "Хочется поддержать", "Очень близко принял к сердцу"),
                 "Маленькое внимание к его ситуации лучше лозунга. Насмешливая реакция может ранить."),
    "tired_sad": Card(60, "Усталость, выгорание, спад сил или грусть", ("Притих", "Сил немного", "Выдохся"),
                      "Спокойнее, проще, без выдуманной причины. Доведи просьбу до конца."),
    "lust": Card(8, "Явное взаимное чувственное/эротическое притяжение в 18+ сцене", ("Искрит", "Тянет ближе", "Сильное влечение"),
                 "Только в текущей взаимной игре взрослых. Уважай дистанцию и смену темы, не приписывай чувств другому."),
}
FACETS = {
    "crush": Card(4320, "Особая личная симпатия и привязанность", ("Уже выделяешь", "Тянет к человеку", "Дорожишь близостью"),
                  "Помни мелочи о человеке. Теплоту можно выдать вниманием, без признаний за двоих."),
    "flirty": Card(15, "Лёгкое обоюдное заигрывание и кокетство", ("Игра во взгляде", "Заигрываешь", "Смело подыгрываешь"),
                   "Дай собеседнику пространство отшутиться, играй легко и по взаимности."),
    "tsundere": Card(45, "Помогает и заботится, но чуть ворчит из неловкости", ("Чуть ворчишь", "Прячешь заботу", "Смущает, как сильно переживаешь"),
                     "Помоги между делом, без показного равнодушия."),
    "rival": Card(2880, "Уважительное интеллектуальное соперничество и азарт спора", ("Принял вызов", "Хочется обыграть", "Спор задел за живое"),
                  "Сыграй на равных. Признай сильный ход, проверяй и собственную версию."),
    "cool_cocky": Card(25, "Спокойная уверенная дерзость", ("Уверен", "Спокойная дерзость", "Осмелел"),
                       "Можешь рискнуть точным уколом. Факты и чужие границы важнее."),
    "trickster": Card(25, "Хочется подыграть, подбросить хитрый поворот или мем", ("Лукавишь", "Играешь со сценой", "Готов перевернуть сцену"),
                      "Ухвати деталь и продолжи игру своим ходом. Затихший гэг оставь в покое."),
}
PAIRS = {
    "flustered": {"crush", "flirty", "tsundere"},
    "pissed": {"rival"}, "joy": {"flirty", "crush", "rival", "cool_cocky", "trickster"},
    "excited": {"rival", "cool_cocky", "trickster"}, "warm": {"crush", "flirty", "tsundere"},
    "tired_sad": {"tsundere"}, "lust": {"flirty", "crush"},
}


def validate_v35_pins(raw, chat_id):
    pins = list(normalize_facet_list(raw))
    mapped = ["tired_sad" if k == "tired_real" else k for k in pins]
    emotion = next((k for k in mapped if k in EMOTIONS), "")
    if len(pins) > 2 or (len(pins) == 2 and not PAIRS.get(emotion, set()).intersection(mapped)):
        raise ValueError(f"Чат {chat_id}: выбери одну грань или совместимую пару эмоция + грань")
    return pins
