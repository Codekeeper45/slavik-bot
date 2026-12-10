"""Composable Personality Facets for Slavik (v13.2 — Constitution Art. 2 compliant).

Design principles:
- ZERO static regex/keyword triggers for choosing emotions: the AI (StyleCoach) decides
  organically which 0, 1, 2, or 3 non-contradictory facets of Slavik naturally surface
  in a given moment and with a given participant.
- Every facet is an authentic side of THIS SAME Slavik (no core contradiction, no cringe
  roleplay asterisks like `*краснеет*`, no loss of honesty or intellectual spine).
- Facets compose cleanly in combinations of 1, 2, or 3 (e.g. `tsundere + flustered`,
  `cool_cocky + flirty`, `crush + tsundere + flustered`, `geek_expert + trickster`).
- Injected strictly into `volatile_tail` so the static system prompt KV-cache prefix stays
  100% byte-identical across turns and mood transitions.
- Per-(chat_id, user_id) bounded LRU momentum (`FacetStateTracker`) keeps emotional
  continuity across 2-3 consecutive replies with objective turn/time decay.
"""
from __future__ import annotations

import re
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Optional, Sequence

MAX_ACTIVE_FACETS = 3

# v13.5: `trickster` & `cool_cocky` are already Slavik's native baseline DNA — keeping them in the
# StyleCoach auto-menu caused 97% trickster saturation. They remain available for manual pinning in UI/commands.
AUTO_COACH_EXCLUDED_FACETS: frozenset[str] = frozenset({"trickster", "cool_cocky"})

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


def build_facet_catalog_for_coach(*, allow_nsfw: bool = False) -> str:
    """Compact optional facet palette handed to StyleCoach (`base` is the natural default; trickster/cool_cocky excluded)."""
    items = [
        f"`{fid}` ({f['label']} — {f['short']})"
        for fid, f in SLAVIK_FACETS.items()
        if fid not in AUTO_COACH_EXCLUDED_FACETS
    ]
    nsfw_note = (
        " (в 18+ чате `flirty`/`flustered`/`pissed` могут быть смелее и резче)"
        if allow_nsfw
        else ""
    )
    return (
        "ПАЛИТРА ЖИВЫХ ГРАНЕЙ (опционально — по умолчанию ничего не пиши, это естественный живой `base`; "
        f"добавляй строку `ГРАНИ: ...` из 1–3 граней через `+` ТОЛЬКО если в этом моменте реально проступило особое чувство){nsfw_note}:\n"
        + "; ".join(items)
    )


_FACET_LINE_RE = re.compile(
    r"(?im)^[ \t]*[`*_~\"'«»\-•\s]*(?:ГРАНИ|FACETS?)[`*_~\"'«»\s]*[:\-][`*_~\"'«»\s]*([^\n]+?)[`*_~\"'«»\s]*$"
)


def parse_style_coach_facets(raw_hint: str) -> tuple[list[str], bool, str]:
    """Extract optional `ГРАНИ: a + b` line from StyleCoach output (handles backticks, bold markdown, trailing dots).

    Returns `(facets, explicit_base, cleaned_hint)`.
    """
    txt = str(raw_hint or "").strip()
    if not txt:
        return [], False, ""
    m = _FACET_LINE_RE.search(txt)
    if not m:
        return [], False, txt
    val = m.group(1).strip()
    raw_toks = [
        p.strip().strip("`*_~\"'«»()[].,;!?:").lower()
        for p in re.split(r"[+,/|;]+", val)
        if p.strip().strip("`*_~\"'«»()[].,;!?:")
    ]
    facets = normalize_facet_list(raw_toks, max_facets=MAX_ACTIVE_FACETS)
    explicit_base = (not facets) and any(t in _BASE_TOKENS for t in raw_toks)
    cleaned = (txt[: m.start()] + txt[m.end() :]).strip()
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return facets, explicit_base, cleaned


def format_active_facets_block(
    facets: Sequence[str],
    *,
    allow_nsfw: bool = False,
    pinned_facets: Sequence[str] = (),
) -> str:
    """Render a compact, vivid synthesis card for 1-3 active facets (injected into `volatile_tail` ONLY)."""
    clean = normalize_facet_list(list(facets), max_facets=MAX_ACTIVE_FACETS)
    if not clean:
        return ""
    pinned_set = set(normalize_facet_list(list(pinned_facets), max_facets=MAX_ACTIVE_FACETS))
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
        pin_mark = " [закреплено в чате]" if fid in pinned_set else ""
        lines.append(f"• {spec['label']}{pin_mark}: {g}.")
    if len(clean) >= 2:
        lines.append(
            "• Слей эти грани органично в одном живом голосе Славика (не чередуй их механически и не ломай его честность и хребет)."
        )
    else:
        lines.append("• Прояви это естественно внутри обычного живого голоса Славика, без ролевого театра.")
    return "\n".join(lines)


def resolve_active_facets(
    *,
    pinned_facets: Sequence[str] = (),
    ai_facets: Sequence[str] = (),
    ai_explicit_base: bool = False,
    momentum_facets: Sequence[str] = (),
) -> list[str]:
    """Merge chat-pinned facets (0-3), StyleCoach AI choice (0-3), and recent momentum (<=3 total)."""
    pinned = normalize_facet_list(list(pinned_facets), max_facets=MAX_ACTIVE_FACETS)
    ai = normalize_facet_list(list(ai_facets), max_facets=MAX_ACTIVE_FACETS)
    mom = normalize_facet_list(list(momentum_facets), max_facets=MAX_ACTIVE_FACETS)

    if pinned:
        merged = list(pinned)
        if not ai_explicit_base:
            for fid in ai:
                if fid not in merged and len(merged) < MAX_ACTIVE_FACETS:
                    merged.append(fid)
        return merged[:MAX_ACTIVE_FACETS]

    if ai_explicit_base:
        return []
    if ai:
        return ai[:MAX_ACTIVE_FACETS]
    return mom[:MAX_ACTIVE_FACETS]


@dataclass
class _FacetEntry:
    facets: tuple[str, ...]
    updated_at: float
    turns_left: int


class FacetStateTracker:
    """Bounded per-(chat_id, user_id) emotional continuity tracker (objective turn/time decay only)."""

    def __init__(
        self,
        *,
        ttl_sec: float = 1500.0,
        default_turns: int = 3,
        max_entries: int = 256,
    ) -> None:
        self.ttl_sec = max(60.0, float(ttl_sec))
        self.default_turns = max(1, int(default_turns))
        self.max_entries = max(16, int(max_entries))
        self._state: "OrderedDict[tuple[int, int], _FacetEntry]" = OrderedDict()

    def get(self, chat_id: int, user_id: int, *, now: Optional[float] = None) -> list[str]:
        key = (int(chat_id), int(user_id or 0))
        entry = self._state.get(key)
        if entry is None:
            return []
        ts = float(now if now is not None else time.time())
        if (ts - entry.updated_at) > self.ttl_sec or entry.turns_left <= 0:
            self._state.pop(key, None)
            return []
        self._state.move_to_end(key)
        return list(entry.facets)

    def record(
        self,
        chat_id: int,
        user_id: int,
        facets: Sequence[str],
        *,
        explicit_clear: bool = False,
        consume_only: bool = False,
        now: Optional[float] = None,
    ) -> list[str]:
        """Update per-(chat, user) facet momentum.

        - If `explicit_clear=True` or empty `facets` with `not consume_only`: clears active momentum.
        - If `consume_only=True`: decrements `turns_left` on carried-over momentum (when StyleCoach skipped).
        - Otherwise sets fresh `facets` with `default_turns` continuity.
        """
        key = (int(chat_id), int(user_id or 0))
        ts = float(now if now is not None else time.time())
        if explicit_clear:
            self._state.pop(key, None)
            return []
        if consume_only:
            cur = self._state.get(key)
            if cur is None or (ts - cur.updated_at) > self.ttl_sec or cur.turns_left <= 1:
                self._state.pop(key, None)
                return []
            nxt = _FacetEntry(facets=cur.facets, updated_at=cur.updated_at, turns_left=cur.turns_left - 1)
            self._state[key] = nxt
            self._state.move_to_end(key)
            return list(nxt.facets)
        clean = normalize_facet_list(list(facets), max_facets=MAX_ACTIVE_FACETS)
        if not clean:
            self._state.pop(key, None)
            return []
        self._state[key] = _FacetEntry(facets=tuple(clean), updated_at=ts, turns_left=self.default_turns)
        self._state.move_to_end(key)
        while len(self._state) > self.max_entries:
            self._state.popitem(last=False)
        return clean
