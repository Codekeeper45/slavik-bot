"""Wave 1. File-backed SQLite, real ingress/cache/erasure and isolated replay."""

import asyncio
import sqlite3
from collections import OrderedDict
from dataclasses import FrozenInstanceError
from types import SimpleNamespace

import numpy as np
import pytest

from slavik_bot.db import Database
from slavik_bot.flight import save_receipts
from slavik_bot.memory_engine import MemoryEngine
from slavik_bot.memory_engine.afterthought import run_chat_afterthought
from slavik_bot.operation_registry import OperationRegistry
from slavik_bot.search_notebook import upsert_person
from slavik_bot.shadow_bench.branch import create_shadow_branch
from slavik_bot.shadow_bench.history import cut_history
from slavik_bot.tg_client import SlavikUserbot
from slavik_bot.vector_memory import EMBED_DIM

CID = -55


@pytest.fixture
async def db(tmp_path):
    database = Database(tmp_path / "wave.db")
    await database.connect()
    try:
        yield database
    finally:
        await database.close()


async def one(db, sql, *args):
    return await (await db.conn.execute(sql, args)).fetchone()


async def live(db, mid, ts, text="текст", uid=77, **kw):
    return await db.ingest_live_message(CID, mid, uid, "Имя", "", None, text, thread_id=7, ts=ts, **kw)


async def test_live_clocks_before_memory_bootstrap(db):
    a, b = await asyncio.gather(live(db, 5, 100), live(db, 5, 100))
    assert a.inserted and not b.inserted and a.msg_seq == b.msg_seq == 1
    assert a.gap_sec is b.gap_sec is None
    with pytest.raises(FrozenInstanceError):
        b.inserted = True
    for mid, ts in [(4, 101), (6, 90)]:
        old = await live(db, mid, ts)
        assert old.inserted and old.msg_seq == 1 and old.gap_sec is None
    await live(db, 7, 110, is_bot=True)
    await live(db, 8, 111, uid=-5)
    await db.save_messages_batch([(CID, 9, 77, "", "", None, "история", "", "", 0, 130, 7)])
    assert (await one(db, "SELECT count(*) FROM memory_source_state"))[0] == 0
    assert (await one(db, "SELECT count(*) FROM chat_people_directory"))[0] == 1
    await db.conn.execute("UPDATE chat_people_directory SET portrait_cursor=1")
    await db.conn.commit()
    await upsert_person(db, CID, 77, "Новое имя", last_seen_ts=9999, msg_count=300)
    await db.update_message_text(CID, 5, "правка", edit_ts=120)
    await MemoryEngine(db).ensure_schema()
    new = await live(db, 10, 150)
    assert (new.previous_msg_id, new.previous_msg_ts, new.gap_sec, new.msg_seq, new.portrait_cursor) == (
        5,
        100,
        50,
        2,
        1,
    )
    assert (await live(db, 11, 150)).gap_sec == 0


async def test_three_uninterrupted_messages_and_late_duplicate(db):
    bot = SlavikUserbot.__new__(SlavikUserbot)
    bot._recent_ingress = OrderedDict()
    for mid, ts, txt in [
        (1, 100, "пока"),
        (2, 64900, "Всем привет"),
        (3, 64903, "Ух денёк"),
        (4, 64907, "Славик, ты тут?"),
        (2, 64910, "дубликат"),
        (5, 66000, "потом"),
    ]:
        bot._remember_ingress(await live(db, mid, ts, txt))
    facts = bot.ingress_series_facts(CID, 7, 77, 4)
    assert facts["msg_ids"] == [2, 3, 4]
    assert facts["gap_before_series_sec"] == pytest.approx(64800)
    assert bot.ingress_series_facts(CID, 7, 77)["msg_ids"] == [5]
    assert not bot.ingress_series_facts(CID, 8, 77)


async def test_revision_evidence_edit_replay_and_erasure(db):
    args = (CID, 5, 77, "Имя", "", None, "old")
    await db.save_message(*args, ts=100)
    assert await db.update_message_text(CID, 5, "new", edit_ts=150)
    assert not await db.update_message_text(CID, 5, "stale", edit_ts=145)
    await db.save_messages_batch([(*args, "photo", "", 0, 100, 7)])
    await db.save_message(*args, media_desc="фото")
    await db.update_message_media_desc(CID, 5, "описание")
    assert tuple(await one(db, "SELECT text,media_desc,content_rev,edit_ts FROM messages")) == (
        "new",
        "описание",
        2,
        150,
    )
    engine = MemoryEngine(db)
    result = await engine.upsert_memory_item(
        chat_id=CID, family="atomic", statement="new", speaker_user_id=77, source_msg_id=5
    )
    assert (await one(db, "SELECT content_rev FROM memory_evidence WHERE item_version_id=?", result["id"]))[
        0
    ] == 2
    assert tuple(await one(db, "SELECT content_rev,availability FROM memory_source_state")) == (2, "edited")
    assert (await live(db, 5, 160)).content_rev == 2
    await db.delete_messages_by_ids(CID, [5])
    assert tuple(await one(db, "SELECT content_rev,availability FROM memory_source_state")) == (2, "erased")
    opened = await engine.memory_open(chat_id=CID, ref=str(result["id"]), view="sources")
    assert opened["sources"][0]["availability"] == "erased"
    await db.save_message(*args)
    assert await db.save_messages_batch([(*args, "", "", 0, 100, 7)]) == 0
    assert not (await live(db, 5, 200)).inserted
    assert await db.get_message_by_id(CID, 5) is None


async def test_receipt_enrichment_and_retry(db):
    await save_receipts(db.conn, CID, "turn", [15], [])
    proof = {
        "tool": "delivery_receipt",
        "sent_ids": [15],
        "ok": True,
        "expected_topic": 7,
        "actual": [{"id": 15, "chat": CID, "topic": 7}],
    }
    await save_receipts(
        db.conn,
        CID,
        "turn",
        [15],
        [proof],
        requester_id=77,
        operation_id="op-1",
        source_msg_id=10,
        delivery_kind="art",
        delivery_group_id="g",
        delivery_revision=3,
    )
    await save_receipts(db.conn, CID, "", [15], [], verified=0, thread_id=0, target_thread=0)
    row = await one(db, "SELECT * FROM delivery_receipts WHERE msg_id=15")
    assert (
        row["thread_id"],
        row["target_thread"],
        row["verified"],
        row["requester_id"],
        row["operation_id"],
    ) == (7, 7, 1, 77, "op-1")
    assert (
        row["source_chat_id"],
        row["source_msg_id"],
        row["delivery_kind"],
        row["delivery_group_id"],
        row["delivery_revision"],
        row["turn_id"],
    ) == (CID, 10, "art", "g", 3, "turn")


async def test_legacy_upgrade_twice(db):
    await db.close()
    with sqlite3.connect(db.path) as conn:
        for table, names in (
            ("messages", ["content_rev", "edit_ts"]),
            ("chat_people_directory", ["last_msg_id", "last_msg_ts", "msg_seq", "portrait_cursor"]),
            (
                "delivery_receipts",
                [
                    "requester_id",
                    "operation_id",
                    "source_chat_id",
                    "source_msg_id",
                    "delivery_kind",
                    "delivery_group_id",
                    "delivery_revision",
                ],
            ),
        ):
            for name in names:
                conn.execute(f"ALTER TABLE {table} DROP COLUMN {name}")
        conn.execute(
            "INSERT INTO delivery_receipts(chat_id,msg_id,turn_id,verified) VALUES(-55,10,'prior',1)"
        )
    for _ in range(2):
        await db.connect()
        await MemoryEngine(db).ensure_schema()
        await save_receipts(db.conn, CID, "", [10], [], operation_id="upgrade")
        await db.conn.commit()
        assert tuple(
            await one(db, "SELECT verified,operation_id,delivery_revision FROM delivery_receipts")
        ) == (1, "upgrade", 1)
        await db.close()


async def test_world_s1_vector_and_open_isolation(db):
    eng = MemoryEngine(db)
    vec = np.zeros(EMBED_DIM, dtype=np.float32)
    vec[0] = 1
    ids = []
    for uid, kind, statement in [
        (77, "lesson", "Личный маяк"),
        (77, "operational_skill", "Секретный ключ"),
        (0, "operational_skill", "Внутренний рецепт"),
        (0, "lesson", "Общий пирс"),
    ]:
        r = await eng.upsert_memory_item(
            chat_id=CID, family="experience", subject_user_id=uid, kind=kind, statement=statement, salience=9
        )
        ids.append(r["id"])
        await db.upsert_vec_item(
            chat_id=CID,
            thread_id=0,
            kind="memory_item",
            ref_id=r["id"],
            ts=10,
            author="",
            text=statement,
            vec_blob=vec.astype(np.float16).tobytes(),
            dim=EMBED_DIM,
        )
    await eng.publish_world_snapshot(CID, force=True)

    async def embed(_query):
        return vec

    eng.vec_mem = SimpleNamespace(_get_query_vector=embed)
    eligible = await eng._load_eligible_items_map(CID)
    hits, _ = await eng._supplement_vec_semantic(
        CID, "Личный маяк", eligible, set(), force=True, sender_id=88
    )
    assert [h[0] for h in hits] == [ids[3]]
    for uid in (77, 88, 77):
        s1 = await eng.recall_system1(
            chat_id=CID, query="Личный маяк", sender_id=uid, focused_user_ids=[77], mode_override="pro"
        )
        assert "Общий пирс" in s1.stable_world_block
        assert "Личный маяк" not in s1.stable_world_block
        assert ("Личный маяк" in s1.rendered_dynamic_block) == (uid == 77)
        assert not any(w in str(s1) for w in ("Секретный ключ", "Внутренний рецепт"))
        for idx in range(3):
            opened = await eng.memory_open(chat_id=CID, ref=str(ids[idx]), user_id=uid)
            assert opened["ok"] == (idx == 0 and uid == 77)


async def test_epoch_pair_and_inflight_afterthought(db):
    eng = MemoryEngine(db)
    await eng.ensure_schema()
    await db.conn.executemany(
        "INSERT INTO memory_epochs(chat_id,user_id,epoch,updated_at) VALUES(?,77,?,1)", [(0, 5), (CID, 2)]
    )
    await db.conn.commit()
    snap = await eng.capture_subject_epochs(CID, [77, 88])
    assert snap == {77: (5, 2), 88: (0, 0)}
    assert await eng.epochs_unchanged(CID, snap)
    await db.save_message(CID, 10, 123, "Славик", "", None, "Привет", is_bot=True)
    await db.log_chat_feedback(
        chat_id=CID, bot_msg_id=10, actor_user_id=77, feedback_kind="reaction", emoji="👍"
    )

    async def respond(*args, **kwargs):
        await db.conn.execute("UPDATE memory_epochs SET epoch=3 WHERE chat_id=?", (CID,))
        await db.conn.commit()
        return {"content": '{"episodes":[]}'}

    out = await run_chat_afterthought(db, eng, SimpleNamespace(chat_complete=respond), CID, force=True)
    assert out["skipped"] == "epochs_changed"
    assert await eng.get_epoch_pair(CID, 77) == (5, 3)
    assert not await eng.epochs_unchanged(CID, snap)


async def test_cache_verified_use_and_inflight_fence(db, monkeypatch):
    eng = MemoryEngine(db)
    r = await eng.upsert_memory_item(chat_id=CID, family="atomic", statement="пирс")
    mid = r["id"]
    before = (await eng._load_eligible_bundle(CID))[0][mid]["verified_use_count"]
    assert await eng.record_verified_use(turn_id="turn", item_version_id=mid)
    assert not await eng.record_verified_use(turn_id="turn", item_version_id=mid)
    assert (await eng._load_eligible_bundle(CID))[0][mid]["verified_use_count"] == before + 1
    eng._eligible_cache.clear()
    original = type(db.conn).execute

    async def racing_read(conn, sql, *args, **kwargs):
        cur = await original(conn, sql, *args, **kwargs)
        if "FROM memory_items m" in sql:
            eng._fence_rev += 1
        return cur

    monkeypatch.setattr(type(db.conn), "execute", racing_read)
    assert (await eng._load_eligible_bundle(CID))[0] == {}
    assert not eng._eligible_cache


async def test_forget_targeted_two_phases(db):
    eng = MemoryEngine(db)
    await eng.ensure_schema()
    db.operation_registry = reg = OperationRegistry()
    paths = db.path.parent / "art_originals"
    paths.mkdir()
    for uid in (77, 99):
        await live(db, uid, uid, uid=uid)
        sid = uid + 100
        await save_receipts(db.conn, CID, "t", [sid], [], requester_id=uid, source_msg_id=uid)
        await db.conn.execute(
            "INSERT INTO art_generations(chat_id,msg_id,source_msg_id) VALUES(?,?,?)", (CID, sid, uid)
        )
        await db.conn.execute(
            "INSERT INTO sent_media_log(chat_id,msg_id,media_source,media_key,created_at) VALUES(?,?,'art_gen','k',1)",
            (CID, sid),
        )
        (paths / f"{CID}_{sid}.png").write_bytes(b"local")
    await save_receipts(db.conn, CID, "t2", [201], [], requester_id=99)
    await save_receipts(db.conn, CID, "t3", [202], [], source_msg_id=99)
    await save_receipts(db.conn, -56, "t4", [199], [], requester_id=99)
    await db.conn.executemany(
        "INSERT INTO project_runs(project_id,chat_id,requester_id,state,created_at,updated_at) VALUES(?,?,?,'queued',1,1)",
        [("erase", CID, 99), ("keep", CID, 77), ("peer", -56, 99)],
    )
    await db.conn.execute("CREATE TABLE operational_skills(scope_chat_id INTEGER,subject_user_id INTEGER)")
    await db.conn.executemany("INSERT INTO operational_skills VALUES(?,?)", [(CID, 99), (CID, 77), (-56, 99)])
    await db.conn.commit()
    cleanup = []

    async def worker():
        try:
            await asyncio.Event().wait()
        finally:
            cleanup.append((db._write_lock.locked(), await eng.get_epoch_pair(CID, 99)))

    task = asyncio.create_task(worker())
    reg.register(op_id="op99", kind="art", chat_id=CID, user_id=99)
    reg.bind_task("op99", task)
    reg.register(op_id="op77", kind="tts", chat_id=CID, user_id=77)
    await asyncio.sleep(0)
    result = await asyncio.wait_for(eng.forget_user(chat_id=CID, user_id=99), timeout=5)
    assert cleanup == [(False, (0, 1))] and task.cancelled() and result["cancelled_operations"] == 1
    assert reg.get("op77").is_active
    for name in ("delivery_receipts", "sent_media_log", "art_generations"):
        assert tuple(await one(db, f"SELECT count(*),min(msg_id) FROM {name} WHERE chat_id=?", CID)) == (
            1,
            177,
        )
    assert await one(db, "SELECT 1 FROM delivery_receipts WHERE chat_id=-56 AND requester_id=99")
    assert (paths / "-55_177.png").exists() and not (paths / "-55_199.png").exists()
    assert not await one(db, "SELECT 1 FROM messages WHERE sender_id=99")
    assert (await one(db, "SELECT availability FROM memory_source_state WHERE msg_id=99"))[0] == "erased"
    for name in ("operational_skills", "project_runs"):
        assert (await one(db, f"SELECT count(*) FROM {name}"))[0] == 2


@pytest.mark.parametrize("replay", ["branch", "history"])
async def test_time_travel(db, replay):
    await MemoryEngine(db).ensure_schema()
    for mid in (1, 2, 3, 4):
        await live(db, mid, mid * 100)
    await db.conn.execute("UPDATE chat_people_directory SET portrait_cursor=4")
    await db.conn.executescript("""
        INSERT INTO emotion_state(chat_id,user_id,last_msg_id,last_ts,state_json) VALUES(-55,77,3,200,'{}');
        INSERT INTO entity_dossiers(scope_chat_id,entity_key,created_at,updated_at) VALUES(-55,'u:77',100,300);
        INSERT INTO entity_relations(scope_chat_id,src_key,dst_key,source_msg_id,created_at,updated_at)
            VALUES(-55,'u:77','u:88',3,100,200);
        INSERT INTO delivery_receipts(chat_id,msg_id,ts) VALUES(-55,2,200),(-55,3,200);
        INSERT INTO memory_source_state(chat_id,msg_id,updated_at) VALUES(-55,4,200);
        INSERT INTO project_runs(project_id,chat_id,requester_id,state,created_at,updated_at)
            VALUES('future',-55,77,'queued',100,301);
    """)
    await db.conn.commit()
    branch = create_shadow_branch(db.path)
    if replay == "branch":
        path = branch.prepare_case_db(case_key="cut", chat_id=CID, origin_msg_id=3, context_mode="at_msg_id")[
            "case_db_path"
        ]
    else:
        path = branch.base_db_path
    with sqlite3.connect(path) as conn:
        if replay == "history":
            cut_history(conn, dict(chat_id=CID, origin_msg_id=3, origin_ts=300, sender_id=77))
        for table in (
            "emotion_state",
            "entity_dossiers",
            "entity_relations",
            "memory_source_state",
            "project_runs",
        ):
            assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
        assert conn.execute("SELECT msg_id FROM delivery_receipts").fetchall() == [(2,)]
        assert conn.execute(
            "SELECT last_msg_id,last_msg_ts,msg_seq,portrait_cursor FROM chat_people_directory"
        ).fetchone() == (2, 200, 2, 0)
    assert (await one(db, "SELECT msg_seq FROM chat_people_directory"))[0] == 4


async def test_pruning_does_not_reenter_writer(db):
    await live(db, 99, 100)
    await db.upsert_vec_item(
        chat_id=CID,
        thread_id=7,
        kind="msg",
        ref_id=99,
        ts=100,
        author="x",
        text="исходная реплика",
        vec_blob=None,
        dim=0,
    )
    receipt = await asyncio.wait_for(live(db, 100, 102, max_keep=1), timeout=3)
    assert receipt.msg_seq == 2 and receipt.gap_sec == 2
    assert not await one(db, "SELECT 1 FROM vec_index WHERE ref_id=99")
    assert not await one(db, "SELECT 1 FROM messages WHERE msg_id=99")


async def test_trace_and_background_worker_share_delivery(db):
    from slavik_bot.background_tasks import BackgroundTaskJob, _save_worker_receipts

    await db.save_turn_trace(
        chat_id=CID,
        turn_id="a",
        user_id=77,
        trigger_msg_id=9,
        model="offline",
        steps=[],
        sent_msg_ids=[12],
        prompt_tokens=0,
        cached_tokens=0,
        completion_tokens=0,
        total_ms=1,
    )
    row = await one(db, "SELECT * FROM delivery_receipts")
    assert (row["requester_id"], row["source_msg_id"], row["delivery_kind"]) == (77, 9, "dialogue")
    job = BackgroundTaskJob(
        job_id="bg1",
        chat_id=CID,
        delivery_topic=7,
        delivery_reply=9,
        msg_id=9,
        sender_id=77,
        sender_name="Имя",
        sender_username="",
        task="пример",
        origin_turn_id="a",
        sent_msg_ids=[12],
    )
    await _save_worker_receipts(db, job)
    row = await one(db, "SELECT * FROM delivery_receipts")
    assert (row["target_thread"], row["operation_id"], row["delivery_kind"]) == (7, "bg1", "background_task")
    assert row["verified"] is None
    assert not await one(db, "SELECT 1 FROM sqlite_master WHERE name='sent_media_log'") or not await one(
        db, "SELECT 1 FROM sent_media_log"
    )


async def test_forget_scope_and_delayed_delivery(db):
    eng = MemoryEngine(db)
    await eng.ensure_schema()
    await live(db, 22, 100, uid=99)
    item = await eng.upsert_memory_item(
        chat_id=CID, family="atomic", statement="источник без явного автора", source_msg_id=22
    )
    await db.save_art_generation(
        chat_id=CID,
        msg_id=88,
        refs=[
            {"chat_id": -66, "msg_id": 22},
            {"kind": "avatar", "user_id": 99},
            {"kind": "avatar", "user_id": 77},
        ],
    )
    await eng.forget_user(chat_id=CID, user_id=99)
    assert not (await eng.memory_open(chat_id=CID, ref=str(item["id"])))["ok"]
    art = await db.get_art_generation(CID, 88)
    assert art["refs"] == [{"chat_id": -66, "msg_id": 22}, {"kind": "avatar", "user_id": 77}]
    await save_receipts(db.conn, CID, "late", [89], [], requester_id=99, source_msg_id=22)
    assert not await one(db, "SELECT 1 FROM delivery_receipts WHERE msg_id=89")
    assert await db.save_art_generation(chat_id=CID, msg_id=90, source_msg_id=23)


def test_document_ingress_reads_real_media_before_recording_caption():
    from telethon.tl.types import DocumentAttributeFilename, MessageMediaDocument

    document = SimpleNamespace(
        attributes=[DocumentAttributeFilename("plan.pdf")], mime_type="application/pdf", size=2048
    )
    label, desc = SlavikUserbot._media_label(SimpleNamespace(media=MessageMediaDocument(document=document)))
    assert label == "файл:application/pdf" and "plan.pdf" in desc and "2.0" in desc
