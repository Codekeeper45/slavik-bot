import sqlite3

import pytest

from slavik_bot.db import Database
from slavik_bot.memory_engine.engine import MemoryEngine
from slavik_bot.search_notebook import ensure_search_tables
from slavik_bot.shadow_bench.history import clean_seed, cut_history, manifest
from slavik_bot.shadow_bench.mocks import ShadowMessage
from slavik_bot.turn_context import topic_of
from slavik_bot.voice_lab import ensure_tables


@pytest.mark.asyncio
async def test_replay_uses_original_text_and_no_future_messages(tmp_path):
    path = tmp_path / "seed.db"
    db = Database(path)
    await db.connect()
    try:
        await db.upsert_chat(-55, "чат")
        await ensure_tables(db)
        await ensure_search_tables(db)
        await MemoryEngine(db).ensure_schema()
    finally:
        await db.close()
    original = "строка\n" + "текст " * 150
    with sqlite3.connect(path) as conn:
        for cid, mid, ts, body in [
            (-55, 1, 3, "past"),
            (-55, 2, 4, original),
            (-55, 3, 5, "answer"),
            (-55, 4, 3, "wrong ordering"),
            (-66, 1, 5, "other"),
        ]:
            conn.execute(
                """INSERT INTO messages(chat_id,msg_id,sender_id,sender_name,
                thread_id,text,is_bot,ts) VALUES(?,?,11,'тест',123,?,?,?)""",
                (cid, mid, body, mid == 3, ts),
            )
            cur = conn.execute(
                "INSERT INTO vec_index(chat_id,ref_id,text,ts) VALUES(?,?,?,?)",
                (cid, mid, body, ts),
            )
            conn.execute(
                "INSERT INTO vec_fts(text,vec_id,chat_id,kind) VALUES(?,?,?,?)",
                (body, cur.lastrowid, cid, "msg"),
            )
        for mid, txt in [(2, original.replace("\n", " ")[:600]), (10, "нет сообщения")]:
            conn.execute(
                """INSERT INTO turn_traces(chat_id,trigger_msg_id,ts,user_id,trigger_kind,trigger_text)
                VALUES(-55,?,6,11,'direct',?)""",
                (mid, txt),
            )
        pairs = manifest(conn, 1, 10, 99)
        assert len(pairs) == 2 and pairs[1]["case"]["trace_only"]
        case = pairs[0]["case"]
        assert case["prompts"] == [original] and case["origin_ts"] == 4
        conn.execute(
            "INSERT INTO turn_traces(chat_id,ts,turn_id) VALUES(-55,0,'previous')"
        )
        conn.execute("UPDATE turn_traces SET turn_id='exam' WHERE trigger_msg_id=2")
        for turn in ("previous", "exam", "unknown"):
            conn.execute(
                "INSERT INTO voice_wins(ts,turn_id,scene,reply) VALUES(9,?,'context','example')",
                (turn,),
            )
        conn.execute("INSERT INTO analysis_rows(job_id,msg_id,ts,sender_id,text) VALUES(1,3,5,11,'answer')")
        clean_seed(conn, 1)
        assert conn.execute("SELECT COUNT(*) FROM analysis_rows").fetchone()[0] == 0
        assert [r[0] for r in conn.execute("SELECT turn_id FROM voice_wins")] == [
            "previous"
        ]
        cut_history(conn, case)
        assert not conn.execute("select * from turn_traces").fetchall()
        for table in ("messages", "vec_index", "vec_fts"):
            assert [r[0] for r in conn.execute(f"SELECT text FROM {table}")] == ["past"]
        assert case["forum_topics"] == [{"id": 123, "title": "#123"}]


def test_shadow_message_keeps_topic_without_reply():
    msg = ShadowMessage(
        chat_id=-55,
        msg_id=33,
        sender_id=10,
        sender_name="Участник",
        sender_username="",
        text="текст",
        ts=10,
        thread_id=123,
    )
    assert topic_of(msg) == 123 and msg.reply_to_msg_id is None


def test_chain_replay_uses_separate_authors_and_one_topic():
    from scripts.replay_history import chain_case

    def step(mid, author, thread):
        return {"old":{"sent":[mid+1]}, "case":{"origin_msg_id":mid,"sender_id":author,
                "chat_id":42,"thread_id":thread,"prompts":[str(mid)]}}

    a, b = step(10, 77, 4), step(14, 78, 4)
    out = chain_case([a,b])
    assert out["prompts"] == ["10","14"]
    assert [s["sender_id"] for s in out["chain"]] == [77,78]
    with pytest.raises(ValueError):
        chain_case([a,step(14,77,7)])
    with pytest.raises(ValueError):
        chain_case([b,a])
