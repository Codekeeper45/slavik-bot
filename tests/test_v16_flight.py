"""v16 regression checks. File SQLite, no Telegram or model traffic."""

import json
import time
import zipfile

import httpx
import pytest

from slavik_bot import flight, scenes
from slavik_bot.analysis_jobs import rows
from slavik_bot.db import Database
from slavik_bot.telemetry import telemetry_scope


@pytest.fixture
async def db(tmp_path):
    database = Database(tmp_path / "v16.db")
    await database.connect()
    try:
        await database.upsert_chat(-1005, "Test", "test_group")
        await database.conn.execute("UPDATE chats SET enabled=1")
        await database.conn.commit()
        yield database
    finally:
        await database.close()


async def trace(db, tid, cid=-1005, mid=500):
    return await db.save_turn_trace(
        chat_id=cid,
        turn_id=tid,
        user_id=99,
        trigger_msg_id=mid,
        model="terra",
        steps=[dict(step=i, tool="recall", ok=True, out="example") for i in range(52)],
        trigger_text="example",
        final_text="example",
        prompt_tokens=10,
        cached_tokens=3,
        completion_tokens=4,
        total_ms=140,
        sent_msg_ids=[mid + 1],
        reasoning_preview="private-chain",
    )


async def test_record_scene_and_forget(db):
    await db.save_message(-1005, 500, 99, "Author", "", None, "example", thread_id=22)
    with telemetry_scope(turn_id="test", chat_id=-1005, msg_id=500), flight.bind(db, 22):
        flight.record("context", dict(tail=[500]), sources=[490])
        payload = dict(
            model="terra",
            messages=[dict(role="user", content="original", reasoning="private-chain")],
            tools=[dict(name="recall")],
            prompt_cache_key="private-key",
        )

        async def post(**kwargs):
            return httpx.Response(
                200,
                json=dict(choices=[dict(message=dict(content="output", reasoning_content="private-chain"))]),
            )

        await flight.chat_post(post, json=payload)
        payload["messages"][0]["content"] = "changed"
        await trace(db, "test")
    await db.flight.flush()
    info = await scenes.scene(db, "https://t.me/test_group/22/501")
    assert info["source"] == "captured" and info["timeline"][0]["in_tail"]
    assert "private-" not in json.dumps(info)
    assert info["spans"][1]["data"]["messages"][0]["content"] == "original"
    assert info["spans"][2]["parent_span_id"] == info["spans"][1]["span_id"]
    assert len(info["spans"][-1]["data"]["steps"]) == 52
    await db.close()
    await db.connect()
    await db.log_chat_feedback(chat_id=-1005, bot_msg_id=501, feedback_kind="reaction")
    assert (await scenes.scene(db, "test"))["feedback"][0]["turn_id"] == "test"
    await db.delete_messages_by_ids(-1005, [490])
    assert not await rows(db, "SELECT * FROM trace_blobs")


async def test_private_and_retention(db):
    for cid in [52, -1005]:
        with telemetry_scope(turn_id=str(cid), chat_id=cid, msg_id=500), flight.bind(db, 12):
            flight.record("model.input", dict(messages=[dict(content="example")]))
            await trace(db, str(cid), cid)
    await db.flight.flush()
    assert "example" not in json.dumps(await scenes.scene(db, "52"))
    assert "example" not in json.dumps(await scenes.page(db, chat_id=52))
    assert not await rows(
        db, "SELECT * FROM context_snapshots JOIN trace_spans USING(span_id) WHERE turn_id='52'"
    )
    await db.conn.execute("UPDATE task_runs SET ts=?", (time.time() - 15 * 86400,))
    await db.prune_old_records()
    assert not await rows(db, "SELECT * FROM trace_blobs")
    assert len(await rows(db, "SELECT * FROM trace_spans")) >= 2


async def test_fixed_range_and_gaps(db):
    for mid in range(1, 6):
        await trace(db, "t" + str(mid), mid=mid)
    first = await scenes.page(db, limit=2)
    await trace(db, "late", mid=6)
    await db.save_ai_review(from_trace_id=2, to_trace_id=3, turns_reviewed=2)
    await db.save_ai_review(from_trace_id=4, to_trace_id=6, turns_reviewed=1)
    st = await db.get_ai_reviewer_status()
    assert st["unreviewed_turns"] == 4 and st["watermark_trace_id"] == 0
    rest = await scenes.page(db, after=first["next_after"], through=first["through"])
    assert [t["id"] for t in rest["turns"]] == [4, 5]
    await db.save_ai_review(reviewed_ids=[4,6])
    assert [t["id"] for t in (await scenes.page(db))["turns"]] == [1,5]


def test_project_archive(tmp_path, monkeypatch):
    from slavik_bot.sandbox_worker import SlavikSandboxAPI

    with zipfile.ZipFile(tmp_path / "test.zip", "w") as z:
        z.writestr("demo.py", "import math\nprint(math.pi)")
    sdk = SlavikSandboxAPI()
    monkeypatch.setattr(sdk, "_workspace_dir", lambda: tmp_path)
    info = sdk.check_project("test.zip", [["python3", "demo.py"]])
    assert info["syntax"][0]["ok"] and info["runs"][0]["exit"] == 0
    assert info["imports"] == ["math"] and info["archive"] == "extracted"
