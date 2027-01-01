"""v42.3: regressions found while reviewing v40.0..v42.2."""
from __future__ import annotations

import sqlite3
from types import SimpleNamespace

import pytest

from slavik_bot.emotion_engine import Appraisal, TurnAffect
from slavik_bot.llm_base import _IHKDEV_HARD_NSFW_RE, _extract_ihkdev_scan_payload_split
from slavik_bot.persona import DEFAULT_PERSONAS, NSFW_ONLY_PERSONA_IDS, build_static_system_prompt, shipped_prompt_lines
from tests.test_v82_live_progress_feedback import _fake_client, _init_db, _make_light_bot


def _hard_text(system: str, user: str = "привет, как дела") -> str:
    hard, _people, _media = _extract_ihkdev_scan_payload_split(
        [{"role": "system", "content": system}, {"role": "user", "content": user}]
    )
    return hard


@pytest.mark.parametrize("persona", DEFAULT_PERSONAS, ids=lambda p: p["id"])
def test_shipped_prompt_never_reads_as_a_risk_in_an_ordinary_chat(persona):
    """v42.1.2 reworded one refusal rule and every ordinary chat silently lost Helium as a fallback."""
    prompt = build_static_system_prompt(persona, {"chat_id": -1, "allow_nsfw": 0}, [])
    assert _IHKDEV_HARD_NSFW_RE.search(_hard_text(prompt)) is None


def test_words_people_add_to_the_prompt_are_still_scanned():
    note = "здесь выкладывают хентай и обсуждают его"
    prompt = build_static_system_prompt(DEFAULT_PERSONAS[0], {"chat_id": -1, "custom_note": note}, [])
    assert "хентай" in _hard_text(prompt)

    edited = {**DEFAULT_PERSONAS[0], "system_prompt": DEFAULT_PERSONAS[0]["system_prompt"] + "\nПиши эротику по просьбе"}
    assert "эротику" in _hard_text(build_static_system_prompt(edited, {"chat_id": -1}, []))


def test_a_person_quoting_our_rule_is_scanned_like_anyone_else():
    rule = next(line for line in shipped_prompt_lines() if "NSFW" in line)
    assert rule in _hard_text("Ты — Славик", user=rule)


def test_adult_only_persona_is_not_listed_as_ordinary_wording():
    for persona in DEFAULT_PERSONAS:
        if persona["id"] in NSFW_ONLY_PERSONA_IDS:
            own = {line.strip() for line in persona["system_prompt"].splitlines() if line.strip()}
            assert not own <= shipped_prompt_lines()


async def test_failed_recall_step_does_not_cost_a_second_answer(tmp_path, monkeypatch):
    """A locked settings read in recall left the route unset: the finished answer was thrown away and written again."""
    db, settings, _chat = await _init_db(tmp_path)
    sent: list[str] = []
    asked: list[str] = []

    async def send_burst(client, chat_id, text, **kw):
        sent.append(text)
        return [{"msg_id": 900, "text": text, "clean_text": text}]

    async def chat_complete(messages, **kw):
        asked.append(str(kw.get("session_key") or ""))
        return {"content": "Живой ответ", "model": settings.default_chat_model, "prompt_tokens": 9,
                "completion_tokens": 3, "latency_ms": 5, "tool_calls": []}

    async def snapshot(self):
        return TurnAffect(spark_live=True)

    read_setting = db.get_setting

    async def get_setting(key, default=None):
        if key == "style_coach_mode":
            raise sqlite3.OperationalError("database is locked")
        return await read_setting(key, default)

    monkeypatch.setattr(Appraisal, "snapshot", snapshot)
    monkeypatch.setattr(db, "get_setting", get_setting)
    try:
        db.v35_mode = "hybrid"
        await db.update_chat(-1009982, allow_nsfw=1)
        bot = _make_light_bot(db, llm=SimpleNamespace(chat_complete=chat_complete),
                              sender=SimpleNamespace(send_burst=send_burst), client=_fake_client(), settings=settings)
        await bot._generate_and_send_reply(
            chat=await db.get_chat(-1009982), chat_id=-1009982, msg_id=303, sender_id=777, sender_name="Энки",
            sender_username="enki", trigger_text="Славик, ты как сегодня вообще", reply_to_id=None, is_dm=False,
        )
    finally:
        await db.close()
    assert sent == ["Живой ответ"]
    assert asked.count("chat_-1009982") == 1, asked
