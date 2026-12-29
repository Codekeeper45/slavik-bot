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
WORD_RE = re.compile(r"[A-Za-zА-Яа-яЁё]{5,}")


def _preserve_case(src: str, repl: str) -> str:
    return repl.upper() if src.isupper() else repl


def _corrupt_word(word: str) -> str:
    if len(word) < 5:
        return word
    idx = random.randint(1, len(word) - 2)
    op = random.choice(("swap", "dup", "neighbor", "drop"))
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


def maybe_inject_human_typo(text: str, chance: float = 0.07) -> str:
    """Apply at most 1 subtle realistic keyboard typo on ~7% of casual short messages (never mangling names/ALLCAPS/bot commands)."""
    raw = text or ""
    if not raw or len(raw) > 200 or len(raw) < 16:
        return raw
    if SKIP_RE.search(raw):
        return raw
    if random.random() > chance:
        return raw
    # Never corrupt a leading 1-2 word bot RP command line (e.g. "Поцеловать\n..." for Iris).
    first_nl = raw.find("\n")
    min_pos = 0
    if 0 < first_nl <= 32:
        first_ln = raw[:first_nl].strip()
        if first_ln and len(first_ln.split()) <= 2 and not re.search(r"[.!?,:;]", first_ln):
            min_pos = first_nl + 1
    matches = [
        m for m in WORD_RE.finditer(raw)
        if m.start() >= min_pos
        and not m.group(0).isupper()
        and (m.start() == 0 or not m.group(0)[0].isupper())
    ]
    if not matches:
        return raw
    m = random.choice(matches)
    corrupted = _corrupt_word(m.group(0))
    if corrupted == m.group(0):
        return raw
    return raw[:m.start()] + corrupted + raw[m.end():]


# Stray non-Cyrillic/non-Latin single-token LLM glitches (e.g. Armenian "դատ" at end of a Russian reply, trace #2724).
# Covers Armenian, Georgian, Hebrew, Arabic, Devanagari, Thai, Bengali, Tamil, Hangul, CJK Unified Ideographs.
_STRAY_FOREIGN_SCRIPTS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("armenian", re.compile(r"[\u0530-\u058F]+")),
    ("georgian", re.compile(r"[\u10A0-\u10FF\u1C90-\u1CBF]+")),
    ("hebrew", re.compile(r"[\u0590-\u05FF]+")),
    ("arabic", re.compile(r"[\u0600-\u06FF]+")),
    ("devanagari", re.compile(r"[\u0900-\u097F]+")),
    ("thai", re.compile(r"[\u0E00-\u0E7F]+")),
    ("cjk", re.compile(r"[\u3040-\u30FF\u4E00-\u9FFF\uAC00-\uD7AF]+")),
)
_CYR_RE = re.compile(r"[А-Яа-яЁё]")
_FOREIGN_REQ_RE = re.compile(
    r"(?:перевед|на\s+(?:армян|грузин|япон|китай|корей|араб|иврит|тайск|хинди)|иероглиф|кандзи|катакан|хираган)",
    re.I,
)


_BPE_IMPOSSIBLE_LATIN_RE = re.compile(
    r"(?:q(?!u[aeiouy])|[bcdfghjklmnpqrstvwxz]{5,}|[qzxj]{2}|[aeiouy]{4,}|qut)",
    re.I,
)


def is_bpe_latin_eos_glitch(tok: str) -> bool:
    """Detect unmistakable stray lowercase Latin BPE EOS garbage tokens at the end of Russian replies
    (e.g. 'aquts', 'xzqw', 'kjqv') while strictly preserving real English words, names, tech terms, and slang."""
    w = (tok or "").strip()
    if not w or not w.isascii() or not w.isalpha() or not w.islower():
        return False
    if len(w) < 4 or len(w) > 12:
        return False
    # Zero vowels in a 4+ letter lowercase Latin tail (excluding common abbreviations like 'http','html','ctrl','sync','myth','rhythm','crypt')
    vowels = sum(1 for ch in w if ch in "aeiouy")
    if vowels == 0 and w not in ("http", "https", "html", "ctrl", "grpc", "scss", "tsx", "jsx", "mpeg", "webp", "flac", "opus", "mkv", "pdf", "svg", "sql", "ssh", "vpn", "dns", "tls", "ssl", "cdn", "fps", "gpu", "cpu", "ram", "ssd", "hdd", "usb", "rgb", "cmd", "pwd", "tmp", "usr", "var", "bin", "etc", "dev", "src", "dst", "msg", "str", "int", "chk", "cfg", "pkg", "lib", "app", "bot"):
        return True
    if _BPE_IMPOSSIBLE_LATIN_RE.search(w):
        return True
    return False


def sanitize_stray_foreign_tokens(text: str, *, context_text: str = "") -> str:
    """Strip accidental stray foreign-script garbage tokens (e.g. lone Armenian `դատ` in a Russian reply)
    while strictly preserving code blocks, intentional translations, and scripts present in user context."""
    raw = text or ""
    if not raw or "```" in raw or not _CYR_RE.search(raw):
        return raw
    ctx = context_text or ""
    if ctx and _FOREIGN_REQ_RE.search(ctx):
        return raw
    out = raw
    cyr_count = len(_CYR_RE.findall(out))
    if cyr_count < 8:
        return raw
    for _name, rx in _STRAY_FOREIGN_SCRIPTS:
        if ctx and rx.search(ctx):
            continue
        hits = list(rx.finditer(out))
        if not hits:
            continue
        # Only strip small stray glitches (1-2 short tokens <= 8 chars total), never whole intentional foreign paragraphs
        total_foreign_chars = sum(len(m.group(0)) for m in hits)
        if len(hits) <= 2 and total_foreign_chars <= 8 and total_foreign_chars * 4 < cyr_count:
            out = rx.sub("", out)
            out = re.sub(r"[ \t]{2,}", " ", out)
            out = re.sub(r" +([,.;:!?])", r"\1", out)
            out = re.sub(r"[ \t]+\n", "\n", out).strip()
    return out or raw
