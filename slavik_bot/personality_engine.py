"""Living Personality Dynamics Engine (v12.4.0) — zero-LLM, <2ms per turn.

Provides situational social calibration without rigid rules or prompt bloat:
- Session Mood Momentum (exponential 12-min inertia across energy/sharpness/curiosity/tension)
- Room Atmosphere Reader (crisis vs heated 2-person conflict vs technical debate vs playful banter vs calm)
- Meme & Inside-Joke Lifecycle Decay (demotes overplayed memes so jokes stay fresh)
- Conversational Posture Cues (steelmanning in debates, graceful surprise on factual correction,
  anti-sycophancy spine, intellectual curiosity hooks, brevity/silence mastery)
- Gentle Open-Loop Personal Callbacks (24h per-user cooldown, only in calm moments — never nagging)
- Cross-Model Voice Parity Tuner («Камертон голоса» when running on fallback/non-flagship models)
"""
from __future__ import annotations

import math
import re
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Optional, Sequence

TZ_LOCAL = timezone(timedelta(hours=5))

# Primary flagship models whose native voice already holds full Slavik cadence cleanly
_FLAGSHIP_VOICE_TOKENS: tuple[str, ...] = ("gpt-6.1-terra", "gpt-6.2-sol", "claude-opus", "claude-sonnet")

# Canonical fallback voice anchors used ONLY when a chat has no golden_replies yet
_DEFAULT_VOICE_ANCHORS: tuple[str, ...] = (
    "Точно, Саня. Память решила подставить Павла без суда и следствия",
    "Автокомплит, но у одного он дописывает фразу, а у другого спор за него",
    "Да нормально, бывает. Закрыли тему, что дальше обсуждали?",
)

_CRISIS_RE = re.compile(
    r"(?:обстрел\w*|прил[её]т\w*|сирен[аы]|тревог[аи]\s+воздуш|пво\b|дроны?\s+лет|пожар\b|"
    r"скорую\s+вызв|паническ\w*\s+атак|в\s+больниц[еу]|умер\w*\s+(?:близк|друг|мама|папа|дед|бабушк)|"
    r"суицид|не\s+хочу\s+жить)",
    flags=re.I,
)
_HOSTILE_RE = re.compile(
    r"(?:пош[её]л\s+нахуй|заткнись|завали\s+еб|идиот\w*|дебил\w*|кончен\w*|мраз[ьи]|сука\b|долбо[её]б|"
    r"туп(?:ой|ая|ые)|бесишь\s+меня|отвали\b|ненавижу\s+тебя|хуйню\s+нес[её]шь)",
    flags=re.I,
)
_BANTER_RE = re.compile(
    r"(?:ахах|хаха|ржу|лол|кек|ор[уё]|😂|🤣|💀|🤡|подкол|стеб|стёб|профилактик|бан\s+выпис|\)\))",
    flags=re.I,
)
_DEBATE_RE = re.compile(
    r"(?:аргумент|докажи|бенчмарк|логик[аиу]|ошибаешься|не\s+прав|неверно|чушь|ерунд|по\s+сути|"
    r"статистик|фактче|источник|исследован|сравн[ия]|архитектур|производительност|почему\s+.{18,})",
    flags=re.I,
)
_SYCOPHANCY_PRESSURE_RE = re.compile(
    r"(?:согласись\s+же|ты\s+же\s+согласен|признай\s+(?:уже|что)|ведь\s+правда\s+же|"
    r"скажи\s+(?:им|ему|ей),?\s+что\s+я\s+прав|подтверди,?\s+что\s+я\s+прав|ну\s+я\s+же\s+прав)",
    flags=re.I,
)
_FACTUAL_CORRECTION_RE = re.compile(
    r"(?:https?://|пруф|по\s+документац|в\s+патчноут|на\s+самом\s+деле\s+там|ты\s+перепутал|"
    r"не\s+совсем\s+так|тут\s+ошибк|вообще-то\s+в\s+\d{4}|по\s+логам|по\s+графику|вот\s+цифр)",
    flags=re.I,
)
_CURIOSITY_PERSONAL_RE = re.compile(
    r"(?:я\s+(?:сделал|собрал|написал|нарисовал|попробовал|переехал|устроил|запустил|прошёл|досмотрел|дочитал|решил\s+сделать)|"
    r"делаю\s+(?:свой|свою|игру|проект|бота|сайт|арт|мод|трек)|"
    r"недавно\s+(?:открыл|попробовал|наткнулся|съездил|посмотрел)|"
    r"у\s+меня\s+(?:идея|проект|эксперимент|странн\w+\s+штук))",
    flags=re.I,
)
_CLOSING_OR_TIRED_RE = re.compile(
    r"(?:пош[её]л\s+спать|иду\s+спать|спокойной\s+ночи|споки|вырубаюсь|без\s+сил|устал\w*|"
    r"выгорел\w*|спасибо|пасиб|ладно\s+пока|убежал|до\s+завтра|не\s+лезь|помолчи)",
    flags=re.I,
)


@dataclass
class MoodState:
    energy: float = 0.0      # -1.0 (low/calm/night) .. +1.0 (fired up)
    sharpness: float = 0.0   # -1.0 (warm/soft) .. +1.0 (sarcastic/edgy)
    curiosity: float = 0.0   # 0.0 .. +1.0 (deep intellectual interest)
    tension: float = 0.0     # 0.0 .. +1.0 (room tension / heated debate)
    updated_at: float = 0.0


@dataclass
class RoomAtmosphere:
    kind: str = "calm_chat"  # crisis | heated_conflict | technical_debate | playful_banter | calm_chat
    note: str = ""
    avoid_sarcasm: bool = False
    prefer_brief_or_silent: bool = False


@dataclass
class PersonalityTurnGuidance:
    atmosphere: RoomAtmosphere = field(default_factory=RoomAtmosphere)
    mood_cue: str = ""
    posture_cues: list[str] = field(default_factory=list)
    open_loop_cue: str = ""
    meme_decay_cue: str = ""
    voice_parity_block: str = ""

    def render_dyn_block(self, *, max_chars: int = 580) -> str:
        lines: list[str] = []
        if self.atmosphere.note:
            lines.append(f"• Атмосфера комнаты ({self.atmosphere.kind}): {self.atmosphere.note}")
        if self.mood_cue:
            lines.append(f"• {self.mood_cue}")
        for pc in self.posture_cues[:2]:
            lines.append(f"• {pc}")
        if self.meme_decay_cue:
            lines.append(f"• {self.meme_decay_cue}")
        if self.open_loop_cue:
            lines.append(f"• {self.open_loop_cue}")
        body = "\n".join(lines).strip()
        if len(body) > max_chars:
            body = body[: max_chars - 3].rstrip() + "..."
        if self.voice_parity_block:
            body = (body + "\n" + self.voice_parity_block).strip() if body else self.voice_parity_block
        return body

    def render_style_coach_snippet(self) -> str:
        bits: list[str] = []
        if self.atmosphere.note:
            bits.append(f"Комната={self.atmosphere.kind}: {self.atmosphere.note}")
        if self.mood_cue:
            bits.append(self.mood_cue)
        bits.extend(self.posture_cues[:2])
        if self.meme_decay_cue:
            bits.append(self.meme_decay_cue)
        return " | ".join(bits)[:460]


class SessionMoodTracker:
    """In-memory bounded LRU tracking per-chat conversational momentum (12-min exponential half-life)."""

    def __init__(self, *, half_life_sec: float = 720.0, max_chats: int = 64) -> None:
        self.half_life_sec = max(60.0, float(half_life_sec))
        self.max_chats = max(8, int(max_chats))
        self._states: "OrderedDict[int, MoodState]" = OrderedDict()

    def _decayed(self, st: MoodState, now: float) -> MoodState:
        dt = max(0.0, now - float(st.updated_at or now))
        factor = math.pow(0.5, dt / self.half_life_sec) if dt > 0 else 1.0
        return MoodState(
            energy=st.energy * factor,
            sharpness=st.sharpness * factor,
            curiosity=st.curiosity * factor,
            tension=st.tension * factor,
            updated_at=now,
        )

    def get(self, chat_id: int, *, now: Optional[float] = None) -> MoodState:
        cid = int(chat_id)
        ts = float(now if now is not None else time.time())
        st = self._states.get(cid)
        if st is None:
            return MoodState(updated_at=ts)
        return self._decayed(st, ts)

    def update(
        self,
        chat_id: int,
        *,
        atmosphere_kind: str = "calm_chat",
        dynamic_level: str = "AMBIENT",
        reaction_cat: str = "",
        now: Optional[float] = None,
    ) -> MoodState:
        cid = int(chat_id)
        ts = float(now if now is not None else time.time())
        cur = self.get(cid, now=ts)

        d_e = 0.0
        d_s = 0.0
        d_c = 0.0
        d_t = 0.0
        if atmosphere_kind == "crisis":
            d_e, d_s, d_t = -0.35, -0.60, 0.35
        elif atmosphere_kind == "heated_conflict":
            d_e, d_s, d_t = 0.25, -0.15, 0.55
        elif atmosphere_kind == "technical_debate":
            d_e, d_s, d_c, d_t = 0.30, 0.25, 0.45, 0.20
        elif atmosphere_kind == "playful_banter":
            d_e, d_s, d_t = 0.28, 0.35, -0.15
        elif dynamic_level == "STATIC":
            d_e, d_s = -0.20, -0.15
        elif dynamic_level == "HIGH-IMPACT":
            d_e, d_c = 0.25, 0.30

        if reaction_cat == "funny":
            d_e += 0.15
            d_s += 0.15
        elif reaction_cat == "positive":
            d_t -= 0.10
            d_c += 0.10
        elif reaction_cat == "toxic":
            d_t += 0.25

        nxt = MoodState(
            energy=max(-1.0, min(1.0, cur.energy + d_e)),
            sharpness=max(-1.0, min(1.0, cur.sharpness + d_s)),
            curiosity=max(0.0, min(1.0, cur.curiosity + d_c)),
            tension=max(0.0, min(1.0, cur.tension + d_t)),
            updated_at=ts,
        )
        self._states[cid] = nxt
        self._states.move_to_end(cid)
        while len(self._states) > self.max_chats:
            self._states.popitem(last=False)
        return nxt

    def format_cue(self, chat_id: int, *, now: Optional[float] = None) -> str:
        st = self.get(chat_id, now=now)
        hour = datetime.fromtimestamp(float(now if now is not None else time.time()), TZ_LOCAL).hour
        if st.tension >= 0.55:
            return "Инерция последних минут: в чате только что было жарко — не прыгай резко в дежурное веселье, держи трезвый спокойный тон"
        if st.curiosity >= 0.55 and st.energy >= 0.25:
            return "Инерция последних минут: разговор набрал глубину и азарт — держи живой интерес, не сворачивай в сухую отписку"
        if st.sharpness >= 0.50 and st.tension < 0.35:
            return "Инерция последних минут: чат на волне лёгкого стёба — сохраняй игривый сухой ритм без перегиба"
        if st.energy <= -0.35 or (1 <= hour < 7):
            return "Инерция момента: тихий/ночной ритм — отвечай короче, теплее и честнее обычного, без лишнего шума"
        return ""


class MemeLifecycleTracker:
    """Tracks inside-joke & vault-meme freshness per chat so jokes decay gracefully instead of going stale."""

    def __init__(self, *, decay_window_sec: float = 48 * 3600.0, max_chats: int = 64) -> None:
        self.decay_window_sec = max(3600.0, float(decay_window_sec))
        self.max_chats = max(8, int(max_chats))
        # chat_id -> {meme_key: [timestamps]}
        self._uses: "OrderedDict[int, dict[str, list[float]]]" = OrderedDict()

    def _prune_bucket(self, bucket: dict[str, list[float]], now: float) -> None:
        cutoff = now - self.decay_window_sec
        dead = []
        for k, ts_list in bucket.items():
            kept = [t for t in ts_list if t >= cutoff]
            if kept:
                bucket[k] = kept[-10:]
            else:
                dead.append(k)
        for k in dead:
            bucket.pop(k, None)

    def record_use(self, chat_id: int, meme_key: str, *, now: Optional[float] = None) -> None:
        cid = int(chat_id)
        mk = str(meme_key or "").strip().lower()[:64]
        if not mk:
            return
        ts = float(now if now is not None else time.time())
        bucket = self._uses.setdefault(cid, {})
        self._uses.move_to_end(cid)
        while len(self._uses) > self.max_chats:
            self._uses.popitem(last=False)
        self._prune_bucket(bucket, ts)
        bucket.setdefault(mk, []).append(ts)

    def recent_count(self, chat_id: int, meme_key: str, *, now: Optional[float] = None) -> int:
        cid = int(chat_id)
        mk = str(meme_key or "").strip().lower()[:64]
        bucket = self._uses.get(cid)
        if not bucket or not mk:
            return 0
        ts = float(now if now is not None else time.time())
        self._prune_bucket(bucket, ts)
        return len(bucket.get(mk) or ())

    def rank_and_filter_memes(
        self,
        chat_id: int,
        meme_hits: Optional[Sequence[dict[str, Any]]],
        *,
        recent_bot_replies: Optional[Sequence[str]] = None,
        now: Optional[float] = None,
    ) -> tuple[list[dict[str, Any]], str]:
        """Demote saturated memes (used >=2x recently or echoed in last 6 bot turns) behind fresh ones."""
        if not meme_hits:
            return [], ""
        ts = float(now if now is not None else time.time())
        recent_blob = " ".join(str(x or "").lower() for x in list(recent_bot_replies or ())[-6:])
        scored: list[tuple[int, int, dict[str, Any]]] = []
        tired_titles: list[str] = []
        for idx, mv in enumerate(meme_hits):
            mid_k = f"vault:{int(mv.get('id') or 0)}"
            title = str(mv.get("title") or "").strip()
            cnt = self.recent_count(chat_id, mid_k, now=ts)
            if title and len(title) >= 5 and title.lower() in recent_blob:
                cnt += 2
            if cnt >= 2 and title:
                tired_titles.append(title[:36])
            scored.append((cnt, idx, mv))
        scored.sort(key=lambda t: (t[0], t[1]))
        ranked = [mv for cnt, _, mv in scored if cnt < 4] or [scored[0][2]]
        cue = ""
        if tired_titles:
            cue = (
                f"Затухание мемов: «{', '.join(tired_titles[:2])}» уже крутились недавно — "
                "дай им отдохнуть, если нет идеального повода"
            )
        return ranked, cue


class OpenLoopCallbackTracker:
    """24h per-(chat, user) cooldown so gentle open-loop follow-ups feel natural, never nagging."""

    def __init__(self, *, cooldown_sec: float = 24 * 3600.0, max_entries: int = 256) -> None:
        self.cooldown_sec = max(300.0, float(cooldown_sec))
        self.max_entries = max(32, int(max_entries))
        self._shown: "OrderedDict[tuple[int, int, int], float]" = OrderedDict()

    def pick_gentle_callback(
        self,
        chat_id: int,
        sender_id: int,
        ripe_loops: Sequence[dict[str, Any]],
        *,
        dynamic_level: str,
        atmosphere_kind: str,
        now: Optional[float] = None,
    ) -> str:
        """Select at most 1 ripe personal open-loop for `sender_id` in calm moments (starts 24h cooldown)."""
        if not ripe_loops or int(sender_id or 0) <= 0:
            return ""
        if dynamic_level == "HIGH-IMPACT" or atmosphere_kind in ("crisis", "heated_conflict"):
            return ""
        ts = float(now if now is not None else time.time())
        cid, uid = int(chat_id), int(sender_id)
        for lp in ripe_loops:
            if int(lp.get("subject_user_id") or 0) != uid:
                continue
            if int(lp.get("salience") or 0) < 6:
                continue
            lid = int(lp.get("id") or 0)
            key = (cid, uid, lid)
            last_t = self._shown.get(key, 0.0)
            if last_t and (ts - last_t) < self.cooldown_sec:
                continue
            stmt = re.sub(r"\s+", " ", str(lp.get("statement") or "")).strip()[:120]
            if not stmt:
                continue
            age_d = max(1, int((ts - float(lp.get("authored_at") or ts)) // 86400))
            self._shown[key] = ts
            self._shown.move_to_end(key)
            while len(self._shown) > self.max_entries:
                self._shown.popitem(last=False)
            return (
                f"Незакрытая личная ветка собеседника (~{age_d}д назад, [O-{lid}]): «{stmt}» — "
                "не обязательно, но если разговор спокойный и в тему, можешь между делом спросить, чем кончилось"
            )
        return ""


def analyze_room_atmosphere(
    recent_msgs: Sequence[dict[str, Any]],
    trigger_text: str,
    *,
    sender_id: int = 0,
    bot_id: int = 0,
) -> RoomAtmosphere:
    """Zero-LLM room-reading classifier: crisis / heated_conflict / technical_debate / playful_banter / calm_chat."""
    trig = str(trigger_text or "").strip()
    tail = list(recent_msgs or ())[-10:]
    recent_texts = [str(m.get("text") or "").strip() for m in tail if str(m.get("text") or "").strip()]
    combined_recent = "\n".join(recent_texts[-5:] + [trig])

    # 1. Real physical emergency / severe distress (highest priority!)
    if _CRISIS_RE.search(trig) or _CRISIS_RE.search("\n".join(recent_texts[-3:])):
        return RoomAtmosphere(
            kind="crisis",
            note="реальная тревожная/тяжёлая ситуация — выключи сарказм и чёрный юмор, будь краток, спокоен и по-человечески трезв",
            avoid_sarcasm=True,
            prefer_brief_or_silent=True,
        )

    # 2. Multi-party heated conflict (2+ non-bot speakers trading hostile messages / caps)
    hostile_senders: set[int] = set()
    hostile_hits = 0
    for m in tail[-8:]:
        if m.get("is_bot") or (bot_id and int(m.get("sender_id") or 0) == int(bot_id)):
            continue
        t_m = str(m.get("text") or "").strip()
        if not t_m:
            continue
        is_caps = len(t_m) >= 18 and sum(1 for ch in t_m if ch.isupper()) / max(1, sum(1 for ch in t_m if ch.isalpha())) >= 0.70
        if _HOSTILE_RE.search(t_m) or is_caps:
            hostile_hits += 1
            sid_m = int(m.get("sender_id") or 0)
            if sid_m:
                hostile_senders.add(sid_m)
    if _HOSTILE_RE.search(trig) and sender_id:
        hostile_senders.add(int(sender_id))
        hostile_hits += 1
    if len(hostile_senders) >= 2 and hostile_hits >= 2 and not _BANTER_RE.search(combined_recent):
        return RoomAtmosphere(
            kind="heated_conflict",
            note="между участниками реальная ссора — не подливай масла и не играй в судью/психолога; на спонтанке лучше [SILENT], при прямом обращении — короткий трезвый факт",
            avoid_sarcasm=True,
            prefer_brief_or_silent=True,
        )

    # 3. Substantive technical / conceptual debate
    debate_hits = sum(1 for t_m in recent_texts[-5:] + [trig] if _DEBATE_RE.search(t_m))
    if debate_hits >= 2 or (_DEBATE_RE.search(trig) and len(trig) >= 55):
        return RoomAtmosphere(
            kind="technical_debate",
            note="предметный спор — ценится точность, проверка фактов и честное несогласие по сути без дешёвых ярлыков",
        )

    # 4. Playful banter / teasing / laughs
    banter_hits = sum(1 for t_m in recent_texts[-5:] + [trig] if _BANTER_RE.search(t_m))
    if banter_hits >= 2 or _BANTER_RE.search(trig):
        return RoomAtmosphere(
            kind="playful_banter",
            note="лёгкий стёб и весёлый трёп — уместны сухой юмор, неожиданный поворот или точный стикер",
        )

    return RoomAtmosphere(kind="calm_chat")


def detect_conversational_postures(
    trigger_text: str,
    *,
    dynamic_level: str,
    atmosphere: RoomAtmosphere,
    recent_bot_replies: Optional[Sequence[str]] = None,
    is_reply_to_bot: bool = False,
) -> list[str]:
    """Return 0–2 crisp situational posture cues (steelmanning, anti-sycophancy, surprise, curiosity, brevity)."""
    trig = re.sub(r"\s+", " ", str(trigger_text or "")).strip()
    if not trig or atmosphere.kind == "crisis":
        return []
    cues: list[str] = []
    reps = [str(x or "").strip() for x in list(recent_bot_replies or ())[-4:] if str(x or "").strip()]
    recent_q_spam = len(reps) >= 2 and all(r.rstrip(" )\"'»").endswith("?") for r in reps[-2:])

    # Idea #8: Anti-sycophancy spine under explicit social pressure
    if _SYCOPHANCY_PRESSURE_RE.search(trig):
        cues.append(
            "На тебя давят ради согласия — НЕ прогибайся из вежливости: проверь тезис по существу и держи собственную позицию"
        )

    # Idea #12: Genuine surprise & graceful self-revision when corrected with concrete evidence
    if is_reply_to_bot and _FACTUAL_CORRECTION_RE.search(trig):
        cues.append(
            "Тебе принесли конкретную поправку/факт — если она реально бьёт прошлый тезис, отреагируй живым интересом без покаяний и при желании обнови взгляд через remember(family='self_evolution')"
        )
    # Idea #7: Steelmanning in substantive debate
    elif atmosphere.kind == "technical_debate" and not _CLOSING_OR_TIRED_RE.search(trig):
        cues.append(
            "Культура спора: если не согласен — сначала в полфразы покажи, что понял лучшую версию мысли оппонента, и потом бей в реальное слабое место (без душных лекций)"
        )

    # Idea #5: Genuine curiosity hook on personal craft/project/experience (never during goodbye or question-spam)
    if (
        len(cues) < 2
        and _CURIOSITY_PERSONAL_RE.search(trig)
        and not _CLOSING_OR_TIRED_RE.search(trig)
        and not recent_q_spam
    ):
        cues.append(
            "Собеседник поделился личным проектом или опытом — если реально цепляет, можешь задать 1 точечный нешаблонный вопрос по сути вместо закрытой остроты"
        )

    # Idea #10: Brevity & silence mastery on long emotional vents or tired/closing exchanges
    if len(cues) < 2 and (
        (_CLOSING_OR_TIRED_RE.search(trig) and dynamic_level == "STATIC")
        or (len(trig) >= 420 and "?" not in trig and atmosphere.kind in ("calm_chat", "playful_banter"))
    ):
        cues.append(
            "Мастерство краткости: не отвечай простынёй на простыню — 2–8 точных слов, реакция [react: ...] или сольный стикер здесь сильнее абзаца"
        )

    return cues[:2]


def is_fallback_voice_model(model_name: str) -> bool:
    """True when active model is a non-flagship/fallback engine that benefits from Voice Parity anchoring."""
    m = str(model_name or "").strip().lower()
    if not m:
        return False
    return not any(tok in m for tok in _FLAGSHIP_VOICE_TOKENS)


def build_voice_parity_block(
    active_model: str,
    golden_replies: Optional[Sequence[dict[str, Any]]] = None,
    *,
    style_coach_ok: bool = True,
    max_chars: int = 340,
) -> str:
    """Compact Voice Parity Tuner («Камертон голоса») when running on fallback models or without StyleCoach."""
    if not is_fallback_voice_model(active_model) and style_coach_ok:
        return ""
    samples: list[str] = []
    for gr in list(golden_replies or ())[:4]:
        txt = re.sub(r"\s+", " ", str(gr.get("text") or "")).strip()
        if 12 <= len(txt) <= 130:
            samples.append(txt)
        if len(samples) >= 3:
            break
    if not samples:
        samples = list(_DEFAULT_VOICE_ANCHORS[:3])
    joined = " | ".join(f"«{s[:95]}»" for s in samples[:3])
    block = f"• Камертон голоса Славика (держи тот же живой ритм и краткость, не копируй дословно): {joined}"
    if len(block) > max_chars:
        block = block[: max_chars - 3].rstrip() + "..."
    return block


def compose_personality_guidance(
    *,
    chat_id: int,
    sender_id: int,
    trigger_text: str,
    recent_msgs: Sequence[dict[str, Any]],
    dynamic_level: str,
    active_model: str = "",
    bot_id: int = 0,
    is_reply_to_bot: bool = False,
    style_coach_ok: bool = True,
    golden_replies: Optional[Sequence[dict[str, Any]]] = None,
    recent_bot_replies: Optional[Sequence[str]] = None,
    meme_hits: Optional[Sequence[dict[str, Any]]] = None,
    ripe_open_loops: Optional[Sequence[dict[str, Any]]] = None,
    mood_tracker: Optional[SessionMoodTracker] = None,
    meme_tracker: Optional[MemeLifecycleTracker] = None,
    loop_tracker: Optional[OpenLoopCallbackTracker] = None,
    now: Optional[float] = None,
) -> tuple[PersonalityTurnGuidance, list[dict[str, Any]]]:
    """Single clean entrypoint computing live personality dynamics + ranked fresh memes (<2ms, zero LLM)."""
    ts = float(now if now is not None else time.time())
    atmo = analyze_room_atmosphere(recent_msgs, trigger_text, sender_id=sender_id, bot_id=bot_id)
    mood_cue = ""
    if mood_tracker is not None:
        mood_tracker.update(chat_id, atmosphere_kind=atmo.kind, dynamic_level=dynamic_level, now=ts)
        mood_cue = mood_tracker.format_cue(chat_id, now=ts)

    ranked_memes = list(meme_hits or ())
    meme_decay_cue = ""
    if meme_tracker is not None and ranked_memes:
        ranked_memes, meme_decay_cue = meme_tracker.rank_and_filter_memes(
            chat_id, ranked_memes, recent_bot_replies=recent_bot_replies, now=ts
        )

    postures = detect_conversational_postures(
        trigger_text,
        dynamic_level=dynamic_level,
        atmosphere=atmo,
        recent_bot_replies=recent_bot_replies,
        is_reply_to_bot=is_reply_to_bot,
    )

    loop_cue = ""
    if loop_tracker is not None and ripe_open_loops:
        loop_cue = loop_tracker.pick_gentle_callback(
            chat_id,
            sender_id,
            ripe_open_loops,
            dynamic_level=dynamic_level,
            atmosphere_kind=atmo.kind,
            now=ts,
        )

    vp_block = build_voice_parity_block(
        active_model,
        golden_replies,
        style_coach_ok=style_coach_ok,
    )

    return (
        PersonalityTurnGuidance(
            atmosphere=atmo,
            mood_cue=mood_cue,
            posture_cues=postures,
            open_loop_cue=loop_cue,
            meme_decay_cue=meme_decay_cue,
            voice_parity_block=vp_block,
        ),
        ranked_memes,
    )
