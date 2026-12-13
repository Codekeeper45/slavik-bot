"""Adult coauthor routing, identical hints and historical reaction cutoffs."""

import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from scripts.voice17_run import ADULT_VARIANTS, TERRA, past_reactions, trial
from slavik_bot import style_coach as sc
from slavik_bot import voice_lab
from slavik_bot import voice_v17 as v
from slavik_bot.db import Database
from slavik_bot.persona import build_static_system_prompt
from slavik_bot.tool_domains.dispatch import ToolDispatchMixin


def test_adult_switch_has_no_effect_outside_enabled_groups():
    for setting in v.ADULT:
        for cid, nsfw in ((-101, True), (-101, False), (101, True), (101, False)):
            profile = voice_lab.generation_profile(
                setting, chat_id=cid, allow_nsfw=nsfw
            )
            chat = {"chat_id": cid, "allow_nsfw": nsfw}
            persona = {"id": "slavik", "system_prompt": "Тест"}
            prompt = build_static_system_prompt(persona, chat, [], profile)
            active = nsfw and cid < 0
            assert profile == (setting if active else "dec8_plus")
            assert (v.ADULT_SPEECH in prompt) == active
            if not active:
                assert prompt == build_static_system_prompt(
                    persona, chat, [], "dec8_plus"
                )
                assert v.ADULT_SPEECH not in build_static_system_prompt(
                    persona, chat, [], setting
                )
            assert (
                v.coach_model(profile, {"style_coach_model_override": "custom"}, "base")
                == "custom"
            )
            assert (v.coach_model(profile, {}, "base") == v.STRONG) == (
                active and setting != "v18"
            )
    for setting in ("v17", "v17_duet", "new", "v14", "dec8"):
        assert voice_lab.generation_profile(
            setting, chat_id=-1, allow_nsfw=True
        ) == voice_lab.generation_profile(setting)


@pytest.mark.parametrize("order", ["DCAB", "ABCD"])
async def test_two_strong_variants_share_one_hint(order):
    async def complete(*args, **kwargs):
        assert not kwargs["allow_fallback"]
        model = kwargs["model"]
        return {
            "model": model,
            "content": "готовая реплика" if model == TERRA else "идея",
        }

    mock = SimpleNamespace(chat_complete=AsyncMock(side_effect=complete))
    result = {"coaches": {}, "answers": {}}
    scene = {
        "trigger": {
            "sender_id": 11,
            "sender_name": "Юра",
            "msg_id": 5,
            "text": "И что?",
            "ts": 1750000000,
        },
        "history": [],
        "reply": None,
        "cid": -11,
        "chat": "Test",
        "kind": "direct",
        "intensity": "sharp",
        "nsfw": True,
        "memo": "",
        "refs": "",
    }
    for key in order:
        await trial(mock, scene, result, 12, key, ADULT_VARIANTS)
    calls = mock.chat_complete.call_args_list
    hints = [c.kwargs for c in calls if c.kwargs["model"] != TERRA]
    strong = [c for c in hints if c["model"] == v.STRONG]
    assert len(hints) == 3 and len(strong) == 1
    assert strong[0]["reasoning_effort"] == "low" and strong[0]["max_tokens"] == 2200
    assert sum(v.ADULT_BRIEF in c["messages"][1]["content"] for c in hints) == 2
    assert sum(v.ADULT_SPEECH in c["messages"][0]["content"] for c in hints) == 2
    replies = [c.args[0] for c in calls if c.kwargs["model"] == TERRA]
    for key, messages in zip(order, replies, strict=True):
        assert (v.ADULT_SPEECH in messages[0]["content"]) == (key != "A")
        assert ("дословно" in messages[1]["content"]) == (key == "D")
    for changes in ({"nsfw": False}, {"cid": 11}):
        with pytest.raises(ValueError, match="NSFW group"):
            await trial(mock, scene | changes, result, 12, "D", ADULT_VARIANTS)
    assert mock.chat_complete.call_count == 7


async def test_consult_keeps_route_and_chat_scope(tmp_path):
    db = Database(tmp_path / "voice.db")
    await db.connect()
    try:
        await db.upsert_chat(-11, "Test", "test")
        await db.set_setting("style_coach_enabled", "1")
        await db.set_setting("voice_profile", "v18_duet")
        await db.set_setting("voice_profile_-12", "new")
        assert await voice_lab.voice_profile(db, -11) == "v18_duet"
        assert await voice_lab.voice_profile(db, -12) == "new"

        async def complete(**kwargs):
            return {"model": kwargs["model"], "content": "идея"}

        ctx = SimpleNamespace(
            db=db,
            chat_id=-11,
            chat={},
            speech_profile="v18_duet",
            sender_name="Юра",
            trigger_text="Привет",
            thread_id=0,
            trigger_kind="direct",
            llm=SimpleNamespace(chat_complete=AsyncMock(side_effect=complete)),
            is_owner_verified=False,
            settings=SimpleNamespace(owner_id=1),
        )
        for flag in (1, 0):
            ctx.chat["allow_nsfw"] = flag
            await ToolDispatchMixin._execute_inner(
                SimpleNamespace(ctx=ctx), "style_consult", {"goal": "тон"}
            )
            req = ctx.llm.chat_complete.call_args.kwargs
            assert req["model"] == (v.STRONG if flag else sc.DEFAULT_STYLE_COACH_MODEL)
            assert (v.ADULT_SPEECH in req["messages"][0]["content"]) == bool(flag)
    finally:
        await db.close()


def test_no_future_or_other_chat_reactions():
    with sqlite3.connect(":memory:") as db:
        db.execute(
            "create table message_reactions(chat_id, msg_id, emoji, ts, is_bot_self)"
        )
        db.executemany(
            "insert into message_reactions values (?,?,?,?,?)",
            [
                (-11, 1, "a", 9, 0),
                (-11, 1, "a", 8, 0),
                (-11, 1, "b", 10, 0),
                (-11, 1, "b", 11, 0),
                (-12, 1, "b", 8, 0),
                (-11, 2, "b", 9, 0),
                (-11, 1, "b", 8, 1),
            ],
        )
        history = [{"msg_id": 1}]
        past_reactions(db, -11, 10, history)
        assert history[0]["reactions"] == [{"emoji": "a", "count": 2}]
