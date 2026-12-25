"""v36.1: charm, acting and a tactile medium come back to the art director without losing the clean hands of v35.8-v36.0.2.

Case behind it (A/B of six past orders, 25.12.2026): hands and references became right, but faces turned into a list of
raised brows and parted lips, the medium into "clean cartoon forms", and the advisor's ideas were cut off mid-sentence.
"""

import inspect
import json
from pathlib import Path

import pytest

from slavik_bot import art_evidence
from slavik_bot.art_evidence import IDEAS_LIMIT, whole_sentences
from slavik_bot.art_pipeline import ArtPipeline
from slavik_bot.config import Settings
from slavik_bot.db import Database

CID = -100361
# Length of the new-scene system prompt in v36.0.2: the returned blocks are paid for by the repeated biomechanics.
V3602_NEW_SCENE_CHARS = 9998


class _LLM:
    def __init__(self, reply: str = ""):
        self.calls: list[dict] = []
        self.reply = reply or json.dumps({"prompt": "Scene, Medium & Mood: gouache harbour at dusk"})

    async def chat_complete(self, messages, **kw):
        self.calls.append({"messages": messages, **kw})
        return {"content": self.reply}

    def has_custom_model(self, _name: str) -> bool:
        return True


async def _director(tmp_path: Path, reply: str = "", **kw) -> tuple[dict, str, str]:
    """The real pipeline over a real base: (plan, system prompt, user message)."""
    db = Database(tmp_path / "v361.db")
    await db.connect()
    try:
        llm = _LLM(reply)
        st = Settings(db_path=tmp_path / "v361.db", cliproxy_api_key="k")
        pipe = ArtPipeline(settings=st, db=db, llm=llm, sender=None, quotas=None)  # type: ignore[arg-type]
        plan = await pipe.run_prompt_master("двое в порту", {"chat_id": CID, "allow_nsfw": 0}, "Даша", [], **kw)
        system, user = (m["content"] for m in llm.calls[0]["messages"])
        return plan, system, user
    finally:
        await db.close()


async def _advisor(tmp_path: Path, reply: str) -> tuple[str, str]:
    db = Database(tmp_path / "ideas.db")
    await db.connect()
    try:
        await db.set_setting("art_concepts_enabled", "1")
        llm = _LLM(reply)
        out = await art_evidence.concepts(db, llm, {"chat_id": CID}, "двое в порту", composition="creative")
        return out, llm.calls[0]["messages"][0]["content"]
    finally:
        await db.close()


async def test_charm_blocks_are_back_and_the_director_is_no_longer_technical(tmp_path):
    _, rules, _ = await _director(tmp_path)
    assert rules.startswith("Ты — арт-директор Славика") and "технический" not in rules
    assert "цеплять и не выглядеть типовой ИИ-картинкой" in rules
    assert "Пойми жанр и цель" in rules and "Шутка должна читаться с одного взгляда" in rules
    assert "АТМОСФЕРА через конкретику" in rules and "Чувства передавай телом" in rules
    assert "Когда стиль на твоё усмотрение, рисуй во вкусе Славика" in rules
    assert "двигай смело, под характер и шутку: размах, бег, прыжок" in rules


async def test_beat_is_thought_through_before_staging_and_reaches_the_plan(tmp_path):
    reply = json.dumps({"beat": "  Корабль ушёл без них:\n один смеётся, другой считает деньги  ", "prompt": "Scene, Medium & Mood: x"})
    plan, rules, _ = await _director(tmp_path, reply)
    assert rules.index('"cast"') < rules.index('"beat"') < rules.index('"staging"') < rules.index('"prompt"')
    assert "что почувствует зритель" in rules and "реплика и реакция на неё стоят в одном кадре" in rules
    assert plan["beat"] == "Корабль ушёл без них: один смеётся, другой считает деньги"
    # A stand-in model that skips the field must not break the order.
    bare, _, _ = await _director(tmp_path)
    assert bare["beat"] == "" and bare["prompt"]


async def test_face_is_an_acting_task_and_emotions_are_not_sterilized(tmp_path):
    _, rules, _ = await _director(tmp_path)
    assert "актёрскую задачу и сравнение" in rules and "1–2 решающие черты" in rules
    assert "видимость радужки" not in rules and "степень раскрытия век" not in rules  # the old list of facial parts
    assert "НЕ СТЕРИЛИЗУЙ" in rules
    for feeling in ("циничное спокойствие", "изнеможение", "жалость", "комедийный ужас"):
        assert feeling in rules
    assert "действует в сцене живым человеком" in rules and "не сжимай его в иконку" in rules


async def test_medium_opens_the_prompt_and_optional_sections_stay_optional(tmp_path):
    _, rules, _ = await _director(tmp_path)
    skeleton = rules[rules.index('"prompt": "'):rules.index('"checklist"')]
    order = ["Scene, Medium & Mood:", "Scene & Acting:", "References & Roles:", "Hands & Contact:", "Typography:"]
    assert [skeleton.index(name) for name in order] == sorted(skeleton.index(name) for name in order)
    for old in ("Scene & Framing", "Subjects & Action", "Contact & Depth", "Style & Constraints"):
        assert old not in rules
    assert "`Hands & Contact:` — ТОЛЬКО для сложных хватов" in rules
    assert "clean cartoon forms" in rules and "запрещены, если стиль не задан рефом" in rules
    assert "крупность плана референса" in rules  # a series keeps the manner of its reference


async def test_hands_live_in_one_block_and_the_prompt_did_not_grow(tmp_path):
    _, rules, _ = await _director(tmp_path)
    for once in ("положение большого пальца", "контактная тень", "3D-ориентацию ближней/дальней руки", "Расписаны ОБЕ руки"):
        assert rules.count(once) == 1, once
    assert "Подробно ТОЛЬКО для рук, которые держат предмет, обнимают или касаются, перекрыты или видны крупно" in rules
    assert "мультяшкам и второму плану хватит одной фразы" in rules
    # Protections of v35.8 that made the hands clean.
    assert "из какого плеча или бедра выходит" in rules and "чем перекрыто" in rules
    assert "лежит ОДНА рука героя" in rules and "второго места у неё нет" in rules
    assert len(rules) <= V3602_NEW_SCENE_CHARS


async def test_edit_keeps_its_own_format_and_faces(tmp_path):
    _, rules, _ = await _director(tmp_path, edit_mode=True)
    assert "Base Reference: ...\\nChange: ...\\nPreserve: ...\\nConstraints: ..." in rules
    assert "`Change:` (сразу в самом начале" in rules and "Preserve the original contact positions" in rules
    assert "Change nothing else" in rules and "ПОЛНОСТЬЮ СТЕРЕТЬ" in rules
    # Rules of a new scene would fight the `Change:`-first order and repaint the faces of the base picture.
    for new_scene_only in ("Scene, Medium & Mood", "Scene & Acting", "Hands & Contact", '"beat"', "НЕ СТЕРИЛИЗУЙ"):
        assert new_scene_only not in rules
    assert "мимику меняй, только если об этом просили" in rules


async def test_director_carries_the_advisors_idea_through(tmp_path):
    _, _, user = await _director(tmp_path, creative_ideas="1. Порт в тумане.", creative_source="Gemini")
    head = next(line for line in user.splitlines() if line.startswith("КРЕАТИВНЫЕ ИДЕИ СЦЕНЫ ОТ СОВЕТНИКА (Gemini)"))
    assert "выбери более сильный режиссёрский ход" in head and "не стерилизуя" in head
    assert "необязательные" not in head
    assert "в споре со словами человека прав человек" in head
    _, _, silent = await _director(tmp_path)
    assert "ОТ СОВЕТНИКА" not in silent


async def test_advisor_is_asked_for_two_finished_ideas(tmp_path):
    out, brief = await _advisor(tmp_path, "1. Порт в тумане.\n2. Маяк гаснет.")
    assert out == "1. Порт в тумане.\n2. Маяк гаснет."
    assert "ровно 2" in brief and "900–1200 знаков" in brief and "Дай 3" not in brief
    assert "контраст" in brief and "что почувствует зритель" in brief
    assert "узнаваемый культовый предмет" in brief and "ложной оригинальности" in brief
    assert "живая художественная техника" in brief and "свет" in brief
    assert "чередуй планы и ракурсы" in brief and "без картонных наблюдателей" in brief


async def test_long_advice_reaches_the_director_without_a_broken_phrase(tmp_path):
    sentence = "Туман съедает мачты, а смотритель спокойно пьёт чай."
    long_reply = " ".join([sentence] * 40)
    assert len(long_reply) > IDEAS_LIMIT
    out, _ = await _advisor(tmp_path, long_reply)
    assert IDEAS_LIMIT - len(sentence) - 1 <= len(out) <= IDEAS_LIMIT and out.endswith(sentence)
    # The director's own limit must not cut what the advisor's limit let through.
    _, _, user = await _director(tmp_path, creative_ideas=out, creative_source="Gemini")
    assert out in user


@pytest.mark.parametrize(("text", "limit", "want"), [
    ("Коротко", 50, "Коротко"),
    ("Первая мысль. Вторая оборвалась на полусл", 30, "Первая мысль."),
    ("Он кричит: «Земля!» И дальше длинный хвост", 25, "Он кричит: «Земля!»"),
    ("Первая идея готова.\n\n2. Вторая только началась", 30, "Первая идея готова."),  # no dangling list number
    ("Безточечныйтекст" * 5, 20, ("Безточечныйтекст" * 5)[:20]),
    (None, 10, ""),
])
def test_whole_sentences(text, limit, want):
    assert whole_sentences(text, limit) == want


def test_skill_teaches_the_same_sections_medium_and_acting():
    skill = (Path(__file__).resolve().parent.parent / "skills" / "art_and_references.md").read_text(encoding="utf-8")
    template = skill[skill.index("## 2."):skill.index("### Честный медиум")]
    order = ["Scene, Medium & Mood:", "Scene & Acting:", "References & Roles:", "Hands & Contact:", "Typography:"]
    assert [template.index(name) for name in order] == sorted(template.index(name) for name in order)
    for old in ("Scene & Framing", "Subjects & Action", "Style & Constraints"):
        assert old not in skill
    assert "Актёрское лицо вместо анатомического перечня" in skill and "Не стерилизуй эмоцию заказа" in skill
    assert "2 законченные идеи" in skill and "clean cartoon forms" in skill
    # Editing format of the skill is untouched.
    assert "Base Reference: Image 1 is the base image to edit cleanly." in skill


def test_deadpan_comedy_rule_in_prompt_master():
    src = inspect.getsource(ArtPipeline.run_prompt_master)
    assert "deadpan" in src and "сухую невозмутимость" in src


@pytest.mark.asyncio
async def test_concepts_uses_configured_style_coach_model_for_glm_and_fallback(tmp_path):
    db = Database(tmp_path / "t.db")
    await db.connect()
    try:
        await db.set_setting("art_concepts_enabled", "1")
        await db.set_setting("art_concepts_model", "custom/gemini-4-helium")
        await db.set_setting("style_coach_model", "custom/glm-5.3-flash")
        called: list[str] = []

        class FakeLLM:
            custom_base_url = "https://custom.local"
            custom_api_key = "k"
            custom_models = ("gemini-4-helium", "glm-5.3-flash")

            async def chat_complete(self, messages, **kwargs):
                mdl = kwargs.get("model", "")
                called.append(mdl)
                if "gemini" in mdl:
                    raise TimeoutError("helium timeout")
                return {"content": "1. Идея от custom GLM.", "model": mdl}

        out = await art_evidence.concepts(db, FakeLLM(), {"chat_id": -1001}, "комикс", composition="creative")
        assert out == "1. Идея от custom GLM."
        assert called == ["custom/gemini-4-helium", "custom/glm-5.3-flash"]
    finally:
        await db.close()
