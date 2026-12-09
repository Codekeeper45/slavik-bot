"""Living Personality State & Memory Support (v12.4.1 — Constitution Art. 2 compliant).

ZERO semantic regex/keyword classifiers! All contextual interpretation (depth, tone, conflict reading,
debates, anti-sycophancy, curiosity, brevity) is performed strictly by AI models (StyleCoach + primary LLM).

This module provides ONLY objective, factual state & memory telemetry (<1ms per turn):
- SessionMoodTracker: exponential 12-min decay from objective incoming emoji reactions + local night rhythm.
- MemeLifecycleTracker: objective 48h usage count of sent `media_vault` memes so overused memes rest.
- OpenLoopCallbackTracker: objective 24h per-(chat, user, loop) cooldown on AI-extracted `open_loops`.
- Voice Parity Tuner («Камертон голоса»): 3 real top-liked Slavik quotes injected only when running on
  non-flagship fallback models or without StyleCoach.
"""
from __future__ import annotations

import math
import re
import time
from collections import OrderedDict
from dataclasses import dataclass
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


@dataclass
class MoodState:
    energy: float = 0.0      # -1.0 (calm/night) .. +1.0 (lively)
    sharpness: float = 0.0   # -1.0 (warm) .. +1.0 (playful/sharp)
    tension: float = 0.0     # 0.0 .. +1.0 (accumulated negative/toxic reactions)
    updated_at: float = 0.0


@dataclass
class PersonalityTurnGuidance:
    mood_cue: str = ""
    open_loop_cue: str = ""
    meme_decay_cue: str = ""
    voice_parity_block: str = ""

    def render_dyn_block(self, *, max_chars: int = 520) -> str:
        lines: list[str] = []
        if self.mood_cue:
            lines.append(f"• {self.mood_cue}")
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
        bits = [b for b in (self.mood_cue, self.meme_decay_cue) if b]
        return " | ".join(bits)[:320]


class SessionMoodTracker:
    """In-memory bounded LRU tracking objective reaction momentum (12-min exponential half-life)."""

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
        reaction_cat: str = "",
        now: Optional[float] = None,
    ) -> MoodState:
        """Update mood strictly from objective incoming reaction categories (positive/funny/toxic)."""
        cid = int(chat_id)
        ts = float(now if now is not None else time.time())
        cur = self.get(cid, now=ts)

        d_e = 0.0
        d_s = 0.0
        d_t = 0.0
        if reaction_cat == "funny":
            d_e += 0.25
            d_s += 0.25
        elif reaction_cat == "positive":
            d_e += 0.15
            d_t -= 0.15
        elif reaction_cat == "toxic":
            d_t += 0.35

        nxt = MoodState(
            energy=max(-1.0, min(1.0, cur.energy + d_e)),
            sharpness=max(-1.0, min(1.0, cur.sharpness + d_s)),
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
            return "Недавние реакции на твои сообщения были негативными — держи спокойный, трезвый градус"
        if st.sharpness >= 0.45 and st.tension < 0.35:
            return "Недавние реплики в чате хорошо зашли на смех — лёгкий игровой ритм чату сейчас близок"
        if 1 <= hour < 7:
            return "Поздняя ночь по местному времени (UTC+5) — спокойный ночной ритм"
        return ""


class MemeLifecycleTracker:
    """Tracks objective vault-meme send frequency per chat over 48h so overplayed memes rest."""

    def __init__(self, *, decay_window_sec: float = 48 * 3600.0, max_chats: int = 64) -> None:
        self.decay_window_sec = max(3600.0, float(decay_window_sec))
        self.max_chats = max(8, int(max_chats))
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
        """Rank fresher vault memes ahead of recently repeated ones (objective usage count only)."""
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
                f"Недавно уже использованные мемы сейфа: «{', '.join(tired_titles[:2])}» "
                "(учитывай, чтобы не заезжать один и тот же мем подряд)"
            )
        return ranked, cue


class OpenLoopCallbackTracker:
    """Objective 24h per-(chat, user, loop) cooldown so AI-extracted open loops surface as optional context."""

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
        now: Optional[float] = None,
    ) -> str:
        """Surface at most 1 ripe personal open-loop for `sender_id` (starts 24h cooldown; AI decides whether to use it)."""
        if not ripe_loops or int(sender_id or 0) <= 0:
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
                "просто память к сведению; сам решай, уместно ли между делом спросить, чем кончилось"
            )
        return ""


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
    active_model: str = "",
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
    """Assemble strictly objective state & memory context + fresh meme ranking (<1ms, zero semantic regex)."""
    ts = float(now if now is not None else time.time())
    mood_cue = mood_tracker.format_cue(chat_id, now=ts) if mood_tracker is not None else ""

    ranked_memes = list(meme_hits or ())
    meme_decay_cue = ""
    if meme_tracker is not None and ranked_memes:
        ranked_memes, meme_decay_cue = meme_tracker.rank_and_filter_memes(
            chat_id, ranked_memes, recent_bot_replies=recent_bot_replies, now=ts
        )

    loop_cue = ""
    if loop_tracker is not None and ripe_open_loops:
        loop_cue = loop_tracker.pick_gentle_callback(chat_id, sender_id, ripe_open_loops, now=ts)

    vp_block = build_voice_parity_block(
        active_model,
        golden_replies,
        style_coach_ok=style_coach_ok,
    )

    return (
        PersonalityTurnGuidance(
            mood_cue=mood_cue,
            open_loop_cue=loop_cue,
            meme_decay_cue=meme_decay_cue,
            voice_parity_block=vp_block,
        ),
        ranked_memes,
    )
