"""
Realistic Russian (ЙЦУКЕН) & English (QWERTY) keyboard typo injector inspired by girl-agent/typos.ts.
Only touches casual short text — NEVER corrupts code blocks, URLs, @mentions, /commands, or numbers.
"""
from __future__ import annotations

import random
import re

RU_NEIGHBORS: dict[str, str] = {
    "й": "цфыв", "ц": "уйфыв", "у": "кцыва", "к": "еувапр", "е": "нкавпр",
    "н": "гепро", "г": "шнпрол", "ш": "щгролд", "щ": "зшолдж", "з": "хщлджэ",
    "х": "ъзджэ", "ъ": "хжэ", "ф": "йцыяч", "ы": "йцувфяч", "в": "уакпысм",
    "а": "квперсми", "п": "анерот", "р": "пнгомь", "о": "ргшльб", "л": "ошщдьбю",
    "д": "лщзжбю", "ж": "дзхэю", "э": "жхъ", "я": "фыч", "ч": "ыясм",
    "с": "ачмви", "м": "вситб", "и": "пасмть", "т": "пирьб", "ь": "ротлбю",
    "б": "лоьюм", "ю": "длбь",
}

EN_NEIGHBORS: dict[str, str] = {
    "q": "wa", "w": "qears", "e": "wrsd", "r": "etdf", "t": "ryfg",
    "y": "tugh", "u": "yihj", "i": "uojk", "o": "ipkl", "p": "ol",
    "a": "qwsz", "s": "awedxz", "d": "serfcx", "f": "drtgvc", "g": "ftyhbv",
    "h": "gyujnb", "j": "huiknm", "k": "jiolm", "l": "kop",
    "z": "asx", "x": "zsdc", "c": "xdfv", "v": "cfgb", "b": "vghn",
    "n": "bhjm", "m": "njk",
}

SKIP_RE = re.compile(r"(```|`[^`]+`|https?://|www\.|t\.me/|@\w+|/[a-zA-Zа-яА-Я])", re.I)
WORD_RE = re.compile(r"[A-Za-zА-Яа-яЁё]{4,}")


def _preserve_case(src: str, repl: str) -> str:
    return repl.upper() if src.isupper() else repl


def _corrupt_word(word: str) -> str:
    if len(word) < 4:
        return word
    idx = random.randint(1, len(word) - 1)
    op = random.choice(("neighbor", "neighbor", "swap", "drop", "dup"))
    if op == "neighbor":
        ch = word[idx]
        neigh = RU_NEIGHBORS.get(ch.lower()) or EN_NEIGHBORS.get(ch.lower()) or ""
        if neigh:
            return word[:idx] + _preserve_case(ch, random.choice(neigh)) + word[idx + 1:]
    if op == "swap" and idx < len(word) - 1:
        return word[:idx] + word[idx + 1] + word[idx] + word[idx + 2:]
    if op == "drop":
        return word[:idx] + word[idx + 1:]
    if op == "dup":
        return word[:idx + 1] + word[idx] + word[idx + 1:]
    return word


def maybe_inject_human_typo(text: str, chance: float = 0.24) -> str:
    """Apply at most 1 realistic keyboard typo on ~24% of casual short messages."""
    raw = text or ""
    if not raw or len(raw) > 220 or len(raw) < 12:
        return raw
    if SKIP_RE.search(raw):
        return raw
    if random.random() > chance:
        return raw
    matches = list(WORD_RE.finditer(raw))
    if not matches:
        return raw
    m = random.choice(matches)
    corrupted = _corrupt_word(m.group(0))
    if corrupted == m.group(0):
        return raw
    return raw[:m.start()] + corrupted + raw[m.end():]
