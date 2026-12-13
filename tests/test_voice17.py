"""V17 is opt-in. No chat or model traffic."""

import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

from scripts.voice17_page import build
from scripts.voice17_run import TERRA, VARIANTS, trial
from slavik_bot import style_coach as sc
from slavik_bot import voice_lab
from slavik_bot import voice_v17 as v
from slavik_bot.db import Database
from slavik_bot.memory_engine.engine import MemoryEngine
from slavik_bot.persona import SLAVIK_DEEP_PROMPT, build_static_system_prompt
from slavik_bot.turn_context import recall_brief


def test_profiles_and_persona():
    assert voice_lab.generation_profile("new") == "dec8_plus"
    assert voice_lab.generation_profile("v14") == "new"
    assert voice_lab.generation_profile("unknown") == "dec8"
    for key, profile in VARIANTS.items():
        p = build_static_system_prompt(
            {"id": "slavik", "system_prompt": SLAVIK_DEEP_PROMPT},
            {},
            [],
            voice_profile=profile,
        )
        assert (v.SPEECH in p) == (key != "A")
        if key != "A":
            assert voice_lab.generation_profile(profile) == profile
            assert ("дословно" in v.tail("идея", profile)) == (key == "D")
    assert not v.tail("", "v17_duet")


async def test_one_shared_hint_two_free_responses():
    async def complete(*args, **kwargs):
        model = kwargs["model"]
        assert not kwargs["allow_fallback"]
        return {
            "model": model,
            "content": "живая реплика" if model == TERRA else "свежий поворот",
        }

    mock = SimpleNamespace(chat_complete=AsyncMock(side_effect=complete))
    result = {"coaches": {}, "answers": {}}
    s = {
        "trigger": {
            "sender_id": 11,
            "sender_name": "Юра",
            "msg_id": 5,
            "text": "И что?",
            "ts": 1750000000,
        },
        "history": [],
        "reply": None,
        "group": "трёп",
        "cid": -11,
        "chat": "Test",
        "kind": "direct",
        "intensity": "sharp",
        "nsfw": False,
        "memo": "M-3 текст",
        "refs": "M-3 · #4",
    }
    for k in "DBCA":
        await trial(mock, s, result, 12, k)
    calls = mock.chat_complete.call_args_list
    assert (
        len(calls) == 7 and len(result["coaches"]) == 3 and len(result["answers"]) == 4
    )
    assert calls[0].kwargs["model"] == sc.DEFAULT_STYLE_COACH_MODEL
    assert (
        calls[3].kwargs["model"] == v.STRONG
        and calls[3].kwargs["reasoning_effort"] == "low"
    )
    for index in [1, 2]:
        assert "свежий поворот" in calls[index].args[0][1]["content"]
        assert "M-3 · #4" in calls[index].args[0][1]["content"]
    assert v.BRIEF in calls[0].kwargs["messages"][1]["content"]
    assert v.BRIEF not in calls[5].kwargs["messages"][1]["content"]


async def test_scope_time_and_speaker(tmp_path):
    db = Database(tmp_path / "local.db")
    await db.connect()
    try:
        await db.upsert_chat(-55, "Test", "test")
        engine = MemoryEngine(db)
        await engine.ensure_schema()
        await db.save_message(-55, 45, 31, "Вася", "", None, "Ира обещала шахматы")
        await engine.upsert_memory_item(
            chat_id=-55,
            statement="Ира обещала шахматы",
            family="atomic",
            subject_user_id=24,
            speaker_user_id=31,
            source_msg_id=45,
        )
        row = dict(
            await (
                await db.conn.execute(
                    "select * from memory_items where subject_user_id=24"
                )
            ).fetchone()
        )
        result = SimpleNamespace(
            shown_refs=["M-" + str(row["id"])], facts_situations=[row], open_loops=[]
        )
        now = time.time() + 1
        note, ids = await v.origins(db, result, -55, 48, now)
        assert ids == [45] and "автор 31" in note and "о ком 24" in note
        assert "0 д. назад" in recall_brief(result, now=now)
        for cid, mid, ts in [
            (-77, 48, now),
            (-55, 45, now),
            (-55, 48, now - 900),
            (11, 48, now),
        ]:
            assert await v.origins(db, result, cid, mid, ts) == ("", [])
        row["is_federated"] = True
        assert await v.origins(db, result, -55, 48, now) == ("", [])
        row["is_federated"] = False
        result.shown_refs = []
        assert await v.origins(db, result, -55, 48, now) == ("", [])
    finally:
        await db.close()


def test_blind_page_hides_partial_records_and_coach(tmp_path):
    (tmp_path / "run.json").write_text(
        json.dumps({"stamp": "test", "n": 2, "variants": VARIANTS})
    )
    row = {
        "id": 1,
        "group": "Test",
        "history": [],
        "reply": "",
        "trigger": "</script><img src=x>",
        "coaches": {"A": "hidden idea"},
        "answers": {k: {"text": "hello"} for k in VARIANTS},
    }
    (tmp_path / "1.json").write_text(json.dumps(row))
    row.update(id=2, trigger="partial record")
    del row["answers"]["A"]
    (tmp_path / "2.json").write_text(json.dumps(row))
    out = tmp_path / "exam.html"
    assert build(tmp_path, out) == 1
    page = out.read_text()
    assert not any(s in page for s in ("partial record", "hidden idea", "<img src=x>"))
    assert out.stat().st_mode & 0o077 == 0


def test_reconstruct_revision_as_seen():
    import sqlite3

    from scripts.voice17_run import restore_text

    with sqlite3.connect(":memory:") as db:
        db.execute("CREATE TABLE message_edits(id,chat_id,msg_id,old_text,edited_at)")
        db.executemany(
            "INSERT INTO message_edits VALUES(?,?,?,?,?)",
            [
                (5, -55, 4, "corrected", 220),
                (3, -55, 4, "original", 170),
                (2, -55, 4, "early", 50),
                (1, -99, 4, "another chat", 160),
            ],
        )
        messages = [
            {"msg_id": 4, "text": "final"},
            {"msg_id": 5, "text": "unchanged"},
            {"msg_id": 4, "text": "final"},
        ]
        restore_text(db, -55, 150, messages)
        assert [m["text"] for m in messages] == ["original", "unchanged", "original"]
