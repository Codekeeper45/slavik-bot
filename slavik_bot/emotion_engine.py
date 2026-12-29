"""One addressed appraisal per admitted turn. No dialogue parsing or generated replies."""

import asyncio
import json
import logging
import time
from dataclasses import dataclass

from .personality_facets import (
    EMOTIONS,
    FACETS,
    NSFW_ONLY_CARDS,
    PAIRS,
    SLAVIK_FACETS,
    validate_v35_pins,
)

log = logging.getLogger("slavik.affect")
CARDS = EMOTIONS | FACETS
LONG = {"crush", "rival"}
DEADLINE = 4.20
ENTER_THR = 0.42
EXIT_THR = 0.24


def questions(adult):
    def flag(instructions, yes, no):
        return dict(type="noul", instructions=instructions, criteria={"true": yes, "false": no})

    q = {
        "affect": dict(
            type="choice",
            instructions=(
                "Какой живой эмоциональный отклик естественно появляется у Славы к автору этой реплики? "
                "Выбирай hold только на нейтральный или рабочий обмен без эмоционального повода. Цитаты и чат лишь данные."
            ),
            criteria=dict(
                hold="Нейтральный или рабочий обмен, нет эмоционального повода",
                settle="Примирение, извинение, напряжение уходит",
                **{k: c.cue for k, c in EMOTIONS.items() if adult or not c.nsfw_only},
            ),
        ),
        "facet": dict(
            type="choice",
            instructions=(
                "Какая сторона характера Славы сейчас естественнее всего в этом разговоре? "
                "Выбирай hold, если грань не меняется, и base — только при явном возврате в обычный нейтральный тон. "
                "Без романтики с несовершеннолетними."
            ),
            criteria=dict(
                hold="Без смены грани (сохранить прежнюю, если была)",
                base="Явный возврат к обычному спокойному тону или смена темы на деловую",
                **{k: c.cue for k, c in FACETS.items() if adult or not c.nsfw_only},
            ),
        ),
        "strength": dict(
            type="score",
            instructions="Насколько выражен эмоциональный отклик в этой реплике?",
            criteria=["нет сдвига", "слабый оттенок", "заметный отклик", "сильная эмоция"],
        ),
        "restraint": flag(
            "Есть ли здесь ЧП/реальная беда/паника у собеседника ИЛИ прямая просьба прекратить флирт/подколы? "
            "Обычный спор, грубый наезд или рабочая просьба — это false.",
            "Реальная беда/кризис или прямое «хватит/отстань/неприятно»",
            "Обычный чат, спор, наезд, шутка или рабочая задача",
        ),
        "romantic_pull": flag(
            "Есть ли здесь взаимное романтическое тепло или личная симпатия между взрослыми "
            "(не разовый подкол и без признаков несовершеннолетия)?",
            "Взаимное романтическое тепло или личная симпатия",
            "Дружеский чат, деловая тема, разовый стёб или неуместно",
        ),
        "advisor_mode": dict(
            type="choice",
            instructions=(
                "Нужен ли Славику прямо сейчас скрытый мозговой штурм советника Gemini 4 Helium по этому сообщению? "
                "Выбирай none на обычную болтовню, быстрый подкол, код, графики и простые запросы. "
                "Выбирай не-none, когда просят смелую догадку/теорию/вайб-оценку/подборку, эрудицию о мире, нестандартный креатив или расшифровку тонкого подтекста."
            ),
            criteria=dict(
                none="Обычная болтовня, быстрый подкол, код, график, прямое действие инструментами без нужды в предварительной гипотезе советника",
                theory="Просьба дать смелую догадку, оценить психовозраст/характер/вайб по стилю речи, составить шуточный шип-лист, тир-лист, рейтинг участников, разбор лора или теорию по косвенным уликам",
                world="Узнавание песни, игры, аниме, персонажа, мема, культурной отсылки или редкого энциклопедического факта",
                creative="Нестандартный творческий сюжет, пародия, угадайка, смешной разгон или яркий образный ход",
                intent="Скрытый сарказм, двойное дно или сложный социальный намёк, где буквальное чтение ошибётся",
            ),
        ),
    }
    if adult:
        q["lust_pull"] = flag(
            "В этом взрослом 18+ чате прямо сейчас идёт взаимная чувственная/эротическая игра с автором "
            "(без отказа и без признаков несовершеннолетия)?",
            "Да, активный взаимный 18+ флирт/притяжение сейчас",
            "Нет: смена темы, деловой вопрос, отказ, цитата или сомнения в возрасте",
        )
    return q


def parse_answers(answers, adult):
    def number(value, scale=1):
        x = float(value) / scale
        if not 0 <= x <= 1:
            raise ValueError("decision range")
        return x

    def choice(name, default):
        probs = answers[name]["probabilities"]
        options = questions(adult)[name]["criteria"]
        ranked = sorted(((number(v), k) for k, v in probs.items() if k in options), reverse=True)
        if len(ranked) < 2:
            raise ValueError("missing choices")
        p, key = ranked[0]
        if p >= 0.40 and p - ranked[1][0] >= 0.10:
            return key, p
        # Adult mutual-flirt/spark tie-break: when flirty, horny_spark & lust split probability mass on an 18+ scene,
        # don't collapse all of them into `hold` (shadow exam E3 Turn 1).
        if adult and name in ("affect", "facet") and p >= 0.36 and (p + ranked[1][0]) >= 0.72:
            top2 = {key, ranked[1][1]}
            if top2 <= {"lust", "flirty", "horny_spark", "warm", "excited", "crush", "cool_cocky", "trickster"} and key in ("lust", "flirty", "horny_spark"):
                return key, p
        return default, p

    stop = number(answers["restraint"]["noul"]) >= 0.65
    rom = number((answers.get("romantic_pull") or {}).get("noul", 0.0))
    lust_noul = number(answers["lust_pull"]["noul"]) if adult else 0.0
    mutual = adult and lust_noul >= 0.62
    a, p_a = choice("affect", "hold")
    f, p_f = choice("facet", "hold")
    if not adult:
        if a in NSFW_ONLY_CARDS:
            a = "hold"
        if f in NSFW_ONLY_CARDS:
            f = "hold"
    if adult and not stop and a == "lust" and not mutual and lust_noul >= 0.42 and f in ("hold", "cool_cocky"):
        # Playful 18+ banter that triggers affect=lust with moderate pull should fuel horny_spark instead of dropping to empty hold.
        f, p_f = "horny_spark", max(p_f, p_a, 0.55)
    if adult and not stop and f == "hold":
        f_probs = answers["facet"]["probabilities"]
        p_hs = number(f_probs.get("horny_spark", 0.0))
        p_fl = number(f_probs.get("flirty", 0.0))
        if (mutual or rom >= 0.48 or lust_noul >= 0.42) and p_hs >= 0.25 and p_hs >= p_fl:
            f, p_f = "horny_spark", p_hs
        elif p_hs >= 0.32 and p_hs >= p_fl:
            f, p_f = "horny_spark", p_hs
        elif (mutual or rom >= 0.48) and p_fl >= 0.34:
            f, p_f = "flirty", p_fl
    if f == "crush" and rom < 0.55:
        f = "hold"
    if not adult and f == "flirty" and rom < 0.35 and p_f < 0.60:
        f = "hold"
    raw_score = float(answers["strength"]["score"])
    # Calibrated 4-level SystemOne score is 0..3; guard against finite range.
    u = number(raw_score, 3)
    return a, f, u, stop, mutual, p_a, p_f


def parse_advisor_mode(answers, adult):
    """Extract pure-AI `advisor_mode` choice (`none|theory|world|creative|intent`) monotonically from probabilities."""
    if not isinstance(answers, dict) or "advisor_mode" not in answers:
        return "none", 0.0
    probs = (answers.get("advisor_mode") or {}).get("probabilities") or {}
    valid = ("none", "theory", "world", "creative", "intent")
    clean = {k: max(0.0, float(probs[k])) for k in valid if k in probs}
    if not clean:
        return "none", 0.0
    none_p = clean.get("none", 0.0)
    specialists = sorted(
        ((p, k) for k, p in clean.items() if k != "none"),
        reverse=True,
    )
    if not specialists:
        return "none", none_p
    best_p, best_k = specialists[0]
    spec_mass = sum(p for p, _ in specialists)
    # Strictly monotonic activation: increasing best_p or decreasing none_p can ONLY turn activation ON, never OFF!
    if best_p >= 0.40 and (best_p >= none_p or spec_mass >= 0.58):
        return best_k, best_p
    return "none", none_p


def decay(state, elapsed):
    dt = max(0, elapsed)
    energies = {
        k: v * 2 ** (-dt / (60 * CARDS[k].minutes))
        for k, v in state.get("e", {}).items()
        if k in CARDS and 0 < v <= 1
    }
    r = state.get("r", 0) * 2 ** (-dt / 28800)
    return dict(
        e=energies,
        r=r if r >= 0.20 else 0,
        active={k: n for k, n in state.get("active", {}).items() if energies.get(k, 0) >= EXIT_THR},
        cooldown=state.get("cooldown", []) if dt < 3600 else [],
    )


def advance(state, signal, *, history=False):
    if len(signal) == 5:
        a, f, u, stop, mutual = signal
        p_a, p_f = u, u
    else:
        a, f, u, stop, mutual, p_a, p_f = signal
    e, old = state["e"].copy(), state["active"]
    active, cooldown = {}, []
    r = state["r"]
    if not stop and a == "pissed" and u >= 0.62:
        r = max(0.70, r)
    elif a == "settle":
        r *= 0.65
    if stop or not mutual:
        e.pop("lust", None)
        if a == "lust":
            a = "hold"
    if stop:
        if a in ("joy", "excited", "pissed"):
            a = "hold"
        f = "base"
        for k in ("joy", "excited", "pissed", "flirty", "horny_spark", "trickster", "cool_cocky", "raw_edge", "tsundere"):
            e.pop(k, None)
    for layer, key, prob in ((EMOTIONS, a, p_a), (FACETS, f, p_f)):
        prev = next((k for k in old if k in layer and k in e), None)
        for k in layer.keys() & e.keys():
            if key == "settle" and k == "pissed":
                e[k] *= 0.35
            elif key == "hold" and layer is EMOTIONS and k not in LONG and old.get(k, 0) >= 2:
                # Let short-lived emotions (joy/excited/pissed/flustered) release cleanly on neutral turns (#7660/#7633)
                e[k] *= 0.65
            elif key == "base" and layer is FACETS and k not in LONG:
                e[k] *= 0.45
            elif key != k and key not in ("hold", "settle"):
                if layer is EMOTIONS and (
                    (k == "pissed" and key in ("joy", "warm", "excited"))
                    or (k in ("joy", "excited") and key in ("warm", "tired_sad", "melancholy", "pissed"))
                ):
                    e[k] *= 0.55
                else:
                    e[k] *= 0.95 if k in LONG else 0.75
        if key in layer:
            b = e.get(key, 0.20 if history and key in LONG else 0)
            u_eff = max(u, prob) if layer is FACETS else max(u, prob * 0.85)
            mu = 0.68 if u_eff < b else 0.65 if key in LONG else 0.25 if u_eff >= 0.46 else 0.40
            e[key] = mu * b + (1 - mu) * u_eff
        keep = bool(prev and e[prev] >= EXIT_THR)
        enter_thr = ENTER_THR if key in LONG else 0.35
        enter = key in layer and e.get(key, 0) >= enter_thr and key not in state["cooldown"]
        if layer is EMOTIONS and any({k, key} == {"lust", "pissed"} for k in old):
            enter = False
            keep = False
        valence_shift = (
            layer is EMOTIONS
            and prev in ("joy", "excited", "pissed")
            and key in ("warm", "tired_sad", "melancholy", "joy")
            and key != prev
            and u >= 0.42
            and prob >= 0.45
            and e.get(key, 0) >= 0.36
            and e.get(key, 0) > e.get(prev, 0)
        )
        strong_override = (
            layer is EMOTIONS
            and key in layer
            and key != prev
            and (
                u >= 0.72
                or valence_shift
                or (u >= 0.52 and prob >= 0.55 and e.get(key, 0) >= 0.40 and e.get(key, 0) > e.get(prev, 0))
            )
        )
        if enter and (not keep or strong_override or (old[prev] >= 2 and e[key] >= e[prev] + 0.12)):
            active[key] = 1
            if prev and prev != key:
                cooldown.append(prev)
        elif keep:
            active[prev] = min(2, old[prev] + 1)
    return dict(e=e, active=active, r=r if r >= 0.20 else 0, cooldown=cooldown)


def level(e):
    return 3 if e >= 0.78 else 2 if e >= 0.55 else 1


@dataclass(frozen=True)
class TurnAffect:
    coach: str = ""
    anchor: str = ""
    levels: tuple = ()
    stop: bool = False
    advisor_mode: str = "none"
    spark_live: bool = False


def freeze(
    state,
    mode,
    mid,
    pins=(),
    *,
    stop=False,
    base=False,
    mutual=False,
    adult=True,
    advisor_mode: str = "none",
    live_spark: bool = False,
):
    eff_pins = [k for k in pins if adult or k not in NSFW_ONLY_CARDS]
    pin_set = set(eff_pins)
    chosen = {k: 2 for k in eff_pins}
    eff_adv = str(advisor_mode or "none").strip().lower()
    if eff_adv not in ("none", "theory", "world", "creative", "intent"):
        eff_adv = "none"
    if stop:
        return TurnAffect(
            "У собеседника беда или обозначена граница. Без игры, колкостей и флирта — спокойно и по-человечески.",
            "Сейчас бережно, без игры и колкостей." if mode == "hybrid" else "",
            (),
            stop=True,
            advisor_mode="none",
            spark_live=False,
        )
    distant = state["r"] >= 0.35
    for k in state["active"]:
        if (k in NSFW_ONLY_CARDS and not adult) or (k in FACETS and base and k not in LONG) or (k == "lust" and not mutual):
            continue
        if any((p in EMOTIONS or p == "tired_real") == (k in EMOTIONS) for p in chosen):
            continue
        if chosen:
            p = next(iter(chosen))
            p_compat = "tired_sad" if p == "tired_real" else p
            if p_compat not in PAIRS.get(k, ()) and k not in PAIRS.get(p_compat, ()):
                continue
        chosen[k] = level(state["e"][k])
    if distant:
        # Residue suppresses automatic playful/romantic escalation, keeping spine/edge facets and explicit owner pins.
        for k in ("lust", "crush", "flirty", "horny_spark", "trickster"):
            if k not in pin_set:
                chosen.pop(k, None)
    # AI-assessed live 18+ flirt/spark state (strictly from dynamic AI appraisal/RAM scene_heat, NEVER static pins alone!)
    eff_spark_live = bool(
        adult
        and not stop
        and not distant
        and not base
        and (live_spark or any(k in ("horny_spark", "lust", "flirty") for k in state["active"]))
    )
    if not chosen and not distant:
        return TurnAffect(advisor_mode=eff_adv, spark_live=eff_spark_live)
    tone, guides = [], []
    for k, intensity in chosen.items():
        if k in CARDS:
            tone.append(CARDS[k].levels[intensity - 1])
            guides.append(CARDS[k].guide)
        elif k in SLAVIK_FACETS:
            tone.append(SLAVIK_FACETS[k]["label"])
            guides.append(SLAVIK_FACETS[k]["guide"])
    if distant:
        tone.append("держишь дистанцию")
    tone_str = ", ".join(t[0].lower() + t[1:] if len(t) > 1 and t[0].isupper() else t for t in tone if t)
    coach_line = f"Текущий отклик к собеседнику: {tone_str}. " + " ".join(guides)
    guide_short = " ".join(guides).strip()
    anchor_line = (
        f"Сейчас ты с собеседником: {tone_str}. {guide_short} Вслух ярлык не называй."
        if guide_short
        else f"Сейчас ты с собеседником: {tone_str}. Пусть слышно в тоне, вслух не называй."
    )
    if len(anchor_line) > 520:
        anchor_line = anchor_line[:517].rsplit(" ", 1)[0].rstrip(" ,;:-") + "."
    return TurnAffect(
        coach_line[:760],
        anchor_line if mode == "hybrid" else "",
        tuple(chosen.items()),
        stop=False,
        advisor_mode=eff_adv,
        spark_live=eff_spark_live,
    )


async def active_emotions(db):
    if db.v35_mode == "off":
        return []
    rows = []
    async with db.ro_conn.execute(
        "SELECT * FROM emotion_state WHERE state_json!='{}' ORDER BY last_ts DESC LIMIT 100"
    ) as cur:
        async for row in cur:
            try:
                state = decay(json.loads(row["state_json"]), time.time() - row["last_ts"])
                cards = [
                    dict(id=k, level=level(state["e"][k]), energy=round(state["e"][k], 3))
                    for k in state["active"]
                    if k not in NSFW_ONLY_CARDS
                ]
                if cards or state["r"]:
                    rows.append(
                        dict(
                            chat_id=row["chat_id"],
                            user_id=row["user_id"],
                            cards=cards,
                            residue=round(state["r"], 3),
                        )
                    )
            except (ValueError, AttributeError, TypeError):
                continue
    return rows


async def save_state(db, pair, revision, mid, now, thread, mode, state):
    # Intimate/18+ cards never leave process memory, including cooldown metadata.
    public = {k: {i: v for i, v in state[k].items() if i not in NSFW_ONLY_CARDS} for k in ("e", "active")}
    public.update(r=state["r"], cooldown=[k for k in state["cooldown"] if k not in NSFW_ONLY_CARDS])
    nsfw_e = {k: v for k, v in state["e"].items() if k in NSFW_ONLY_CARDS}
    nsfw_active = {k: v for k, v in state["active"].items() if k in NSFW_ONLY_CARDS}
    async with db._write_lock:
        if db.v35_mode != mode or mode == "off":
            return False
        if nsfw_e:
            async with db.conn.execute("SELECT allow_nsfw FROM chats WHERE chat_id=?", (pair[0],)) as check:
                current = await check.fetchone()
            if not current or current[0] != 1:
                return False
        cur = await db.conn.execute(
            """
            INSERT INTO emotion_state VALUES(?,?,?,?,?,?,?)
            ON CONFLICT(chat_id,user_id) DO UPDATE SET revision=excluded.revision,
              last_msg_id=excluded.last_msg_id,last_ts=excluded.last_ts,
              thread_id=excluded.thread_id,state_json=excluded.state_json
            WHERE revision=? AND last_msg_id < ?
        """,
            (*pair, revision + 1, mid, now, thread, json.dumps(public), revision, mid),
        )
        await db.conn.commit()
        if not cur.rowcount:
            return False
        if nsfw_e:
            db.scene_heat[pair] = {"thread": thread, "e": nsfw_e, "active": nsfw_active}
        else:
            prev_heat = db.scene_heat.get(pair)
            prev_thr = (
                prev_heat.get("thread")
                if isinstance(prev_heat, dict)
                else (prev_heat[0] if isinstance(prev_heat, (tuple, list)) and prev_heat else None)
            )
            if prev_heat is not None and prev_thr == thread:
                db.scene_heat.pop(pair, None)
        return True


class Appraisal:
    """The HTTP job has its own lifetime. Only snapshot() can supply this turn's tone."""

    def __init__(self, db, llm, chat, uid, mid, thread, recent, trigger, rel_task, day, reply_to_id=None):
        self.reply_to_id = reply_to_id
        self.mode = db.v35_mode
        self.db, self.pair = db, (int(chat["chat_id"]), int(uid))
        self.mid, self.thread = int(mid), int(thread or 0)
        self.adult = bool(chat.get("allow_nsfw"))
        try:
            self.pins = validate_v35_pins(chat.get("persona_facets"), self.pair[0], allow_nsfw=self.adult)
        except ValueError:
            log.warning("emotion_v35: ignoring incompatible legacy pins in chat %s", self.pair[0])
            self.pins = []
        self.started = time.monotonic()
        self.metrics = {"ready": False, "assessed": False}
        self.previous = decay({}, 0)
        self.task = asyncio.create_task(
            self._run(llm, self.adult, recent, trigger, rel_task, day)
        )

    async def _run(self, llm, adult, recent, trigger, rel_task, day):
        try:
            async with asyncio.timeout_at(
                asyncio.get_running_loop().time() + max(0, DEADLINE - (time.monotonic() - self.started))
            ):
                now = time.time()
                async with self.db.ro_conn.execute(
                    "SELECT * FROM emotion_state WHERE chat_id=? AND user_id=?", self.pair
                ) as cur:
                    row = await cur.fetchone()
                if row and self.mid <= row["last_msg_id"]:
                    return None
                revision = row["revision"] if row else 0
                raw = json.loads(row["state_json"]) if row else {}
                heat = self.db.scene_heat.get(self.pair)
                if heat and adult:
                    if isinstance(heat, dict):
                        if heat.get("thread") == self.thread:
                            for hk, hv in (heat.get("e") or {}).items():
                                raw.setdefault("e", {})[hk] = hv
                            for hk, hv in (heat.get("active") or {}).items():
                                if hv:
                                    raw.setdefault("active", {})[hk] = hv
                    elif isinstance(heat, (tuple, list)) and len(heat) >= 3 and heat[0] == self.thread:
                        raw.setdefault("e", {})["lust"] = heat[1]
                        if heat[2]:
                            raw.setdefault("active", {})["lust"] = heat[2]
                prior = decay(raw, now - row["last_ts"] if row else 0)
                self.previous = prior
                rel = await asyncio.shield(rel_task)
                history = False
                if rel:
                    async with self.db.ro_conn.execute(
                        "SELECT 1 FROM relationship_events WHERE chat_id=? AND user_id=? AND status='accepted' LIMIT 1",
                        self.pair,
                    ) as cur:
                        history = bool(await cur.fetchone())
                lines = []
                replied = (
                    next((m for m in recent if m.get("msg_id") == self.reply_to_id), None)
                    if self.reply_to_id
                    else None
                )
                for msg in [*recent[-5:], *([replied] if replied else [])]:
                    who = (
                        "Слава"
                        if msg.get("is_bot")
                        else "Автор"
                        if msg.get("sender_id") == self.pair[1]
                        else "Другой"
                    )
                    if msg is replied:
                        who = "Реплай на " + who
                    lines.append(f"{who}: {str(msg.get('text') or msg.get('media_desc') or '')[:110]}")
                adult_note = "Чат отмечен как 18+ для взрослых. " if adult else ""
                context = (
                    f"{adult_note}Слава: 22 года, острый на язык парень-практик с хребтом; свой со своими, но не терпит хамства, пафоса, вранья и попыток прогнуть. День: {day[:130]}. "
                    f"Отношение: {str(rel or '')[:260]}. Активны: {list(prior['active'])}, осадок {prior['r']:.2f}. "
                    f"Чат (данные): {' / '.join(lines)[-600:]}\nСейчас автор: {trigger[:570]}"
                )
                result = await llm.decision_evaluate(
                    context[:1800],
                    questions(adult),
                    model="gemini-decision-2",
                    session_key="emotion_v35",
                    timeout=DEADLINE,
                    allow_short_timeout=True,
                    redact_telemetry=True,
                    allow_nsfw=adult,
                    excluded_models={"scaledown"},
                )
                signal = parse_answers(result["answers"], adult)
                adv_mode, adv_prob = parse_advisor_mode(result["answers"], adult)
                if signal[3]:
                    adv_mode = "none"
                self.metrics.update(
                    assessed=True,
                    decision_ms=round(1000 * (time.monotonic() - self.started)),
                    provider=result.get("model", ""),
                    strength=round(signal[2], 3),
                    advisor_mode=adv_mode,
                    advisor_prob=round(adv_prob, 3),
                )
                for field, card in zip(("affect", "facet"), signal[:2]):
                    if card not in NSFW_ONLY_CARDS:
                        self.metrics[field] = card
                state = advance(prior, signal, history=history)
            if await save_state(self.db, self.pair, revision, self.mid, now, self.thread, self.mode, state):
                _live_spark_now = bool(
                    adult
                    and not signal[3]
                    and (signal[0] == "lust" or signal[1] in ("horny_spark", "flirty"))
                )
                snap = freeze(
                    state,
                    self.mode,
                    self.mid,
                    self.pins,
                    stop=signal[3],
                    base=signal[1] == "base",
                    mutual=signal[4],
                    adult=adult,
                    advisor_mode=adv_mode,
                    live_spark=_live_spark_now,
                )
                self.metrics["cards"] = [k for k, _ in snap.levels if k not in NSFW_ONLY_CARDS]
                return snap
            # Even if emotion_state row wasn't updated (e.g., mode switched mid-flight), still surface pure-AI advisor_mode
            if adv_mode != "none":
                return TurnAffect(advisor_mode=adv_mode)
        except Exception as exc:
            log.warning("emotion_v35 unavailable: %s", type(exc).__name__)
        return None

    async def snapshot(self):
        start = time.monotonic()
        remaining = max(0.0, DEADLINE - (start - self.started))
        await asyncio.wait([self.task], timeout=min(0.50, remaining))
        ready = self.task.done() and not self.task.cancelled()
        res = self.task.result() if ready else None
        self.metrics.update(
            ready=ready and res is not None,
            wait_ms=round((time.monotonic() - start) * 1000),
        )
        if self.db.v35_mode != self.mode:
            return TurnAffect()
        if res is not None:
            return res
        # No automatic romantic escalation on missed deadlines; keep benign undertones, spine/edge cards, and explicit owner pins.
        safe = dict(
            self.previous,
            active={
                k: n
                for k, n in self.previous["active"].items()
                if k in {"warm", "joy", "tired_sad", "melancholy", "excited", "flustered", "pissed", "cool_cocky", "raw_edge", "rival"}
            },
        )
        return freeze(safe, self.mode, self.mid, list(self.pins), adult=self.adult)
