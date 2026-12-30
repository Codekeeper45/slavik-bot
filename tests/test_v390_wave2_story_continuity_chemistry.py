"""Wave 2. File SQLite, real engine, synthetic Telegram ingress and recorded model decisions."""

import json
import sqlite3
import time
from collections import OrderedDict
from statistics import median
from types import SimpleNamespace

import pytest

from slavik_bot.db import Database
from slavik_bot.memory import MemoryManager
from slavik_bot.memory_engine import EligibleBundle, MemoryEngine, VersionConflictError
from slavik_bot.memory_engine.afterthought import run_chat_afterthought
from slavik_bot.memory_engine.bg_observer import run_passive_chat_observer
from slavik_bot.memory_engine.dossiers import upsert_relation
from slavik_bot.memory_engine.engine import build_continuity_view
from slavik_bot.memory_engine.equations import compute_story_continuity_score, score_relationship_event
from slavik_bot.memory_engine.relationships import record_episode_use
from slavik_bot.prompt_assembler import assemble_chat_messages
from slavik_bot.shadow_bench.branch import create_shadow_branch
from slavik_bot.shadow_bench.history import cut_history
from slavik_bot.tg_client import SlavikUserbot

CID, UID = -421, 77
DAY = 86400


@pytest.fixture
async def engine(tmp_path):
    db = Database(tmp_path / "wave2.db")
    await db.connect()
    try:
        await db.upsert_chat(CID, title="Группа", chat_type="group")
        await db.update_chat(CID, enabled=1, allow_proactive=0)
        eng = MemoryEngine(db)
        await eng.ensure_schema()
        yield eng
    finally:
        await db.close()


async def live(db, mid, text, ts=None, uid=UID):
    return await db.ingest_live_message(
        CID, mid, uid, "Участник", "", None, text, thread_id=7, ts=ts or time.time()
    )


async def one(engine, sql, *params):
    return await (await engine.conn.execute(sql, params)).fetchone()


async def loop(engine, text="Завтра экзамен по физике", **kwargs):
    return await engine.upsert_memory_item(
        chat_id=CID, family="atomic", kind="open_loop", subject_user_id=UID, statement=text, **kwargs
    )


async def episode(engine, **kwargs):
    result = await engine.add_relationship_event(
        chat_id=CID,
        user_id=UID,
        kind="inside_joke",
        summary="Проверяли гравитацию печеньем",
        msg_id=1,
        **kwargs,
    )
    return result["id"]


@pytest.mark.parametrize("hours", [18, 48])
async def test_return_series_and_stable_prefix(engine, hours):
    bot = SlavikUserbot.__new__(SlavikUserbot)
    bot._recent_ingress = OrderedDict()
    now = time.time()
    start = now - hours * 3600
    for mid, text in enumerate(["Экзамен", "Всем привет", "Ух денёк", "Славик, ты тут?"], 1):
        bot._remember_ingress(await live(engine.db, mid, text, start if mid == 1 else now + mid - 2))
    stored = await loop(engine, source_msg_id=1, authored_at=start)
    facts = bot.ingress_series_facts(CID, 7, UID, 4)
    s1 = await engine.recall_system1(chat_id=CID, sender_id=UID, query=text, ingress_facts=facts)
    assert s1.open_loops == []
    assert s1.continuity.ingress_facts["gap_before_series_sec"] == hours * 3600
    assert s1.continuity.ingress_facts["msg_ids"] == [2, 3, 4]
    (story,) = s1.continuity.stories
    assert story["id"] == stored["id"] and story["last_activity_at"] == start
    assert story["story_state"] == "open" and story["version_num"] == 1
    assert story["ref"] in s1.shown_refs

    def assemble(block):
        return assemble_chat_messages(
            static_sys="Постоянный префикс",
            dyn_ctx="",
            recent_msgs=[],
            sender_name="Имя",
            msg_id=4,
            trigger_text=text,
            stable_world_block=s1.stable_world_block,
            continuity_block=block,
        )

    a, b = assemble(""), assemble(s1.render_continuity())
    assert a.prefix_hash == b.prefix_hash and a.dynamic_hash != b.dynamic_hash
    assert story["statement"] in b.messages[-1]["content"]
    assert story["statement"] not in str(b.messages[:-1]) + s1.stable_world_block
    relevant = await engine.recall_system1(chat_id=CID, sender_id=UID, query="экзамен по физике")
    assert relevant.open_loops and story["statement"] not in relevant.render_continuity()


@pytest.mark.parametrize(
    "kind,salience,h",
    [("open_loop", 6, 1.5), ("open_loop", 7, 3), ("open_loop", 8, 5), ("open_loop", 9, 7), ("storyline", 5, 5)],
)
def test_two_clocks(kind, salience, h):
    score = compute_story_continuity_score(
        now_ts=20 * DAY,
        last_activity_at=(20 - h) * DAY,
        last_verified_use_at=20 * DAY,
        kind=kind,
        salience=salience,
    )
    assert score == pytest.approx((0.75 * 0.5 + 0.25) * (salience / 10) ** 2)


async def test_heat_selection_and_no_temperature_archive(engine):
    now = time.time()
    important = await loop(engine, "Защита диплома", authored_at=now - 7 * DAY, salience=9)
    for i in range(23):
        await loop(engine, f"Купить молоко номер {i}", authored_at=now, salience=5)
    old = await engine.upsert_memory_item(
        chat_id=CID,
        family="situation",
        kind="storyline",
        statement="Давняя история",
        participant_user_ids=[UID],
        authored_at=now - 150 * DAY,
    )
    await engine.publish_world_snapshot(CID, force=True)
    assert (await one(engine, "SELECT status FROM memory_items WHERE id=?", old["id"]))[0] == "active"
    bundle = await engine._load_eligible_bundle(CID)
    assert len(bundle.stories_by_user[UID]) == 25
    samples = []
    for _ in range(101):
        t = time.perf_counter_ns()
        view = build_continuity_view(bundle, UID, now_ts=now)
        samples.append((time.perf_counter_ns() - t) / 1e6)
    assert len(view.stories) == 3 and view.stories[0]["id"] == important["id"]
    print("RAM selection median ms", median(samples))
    assert median(samples) < 1


async def test_warm_cold_and_cas(engine):
    async def compare():
        warm = engine._eligible_cache[CID, ()]
        assert isinstance(warm, EligibleBundle) and warm is await engine._load_eligible_bundle(CID)
        assert tuple(warm) == (warm[0], warm[1], warm[2])
        assert warm == await engine._load_eligible_bundle(CID, force_refresh=True)
        return warm.stories_by_user

    await engine._load_eligible_bundle(CID)
    for mid in range(1, 7):
        await live(engine.db, mid, f"событие {mid}")
    a = await engine.apply_story_mutation(
        chat_id=CID,
        action="create",
        kind="storyline",
        participant_user_ids=[UID, 88],
        statement="Подготовка встречи",
        evidence_msg_ids=[1, 2],
    )
    assert (await compare())[88] == (a["id"],)
    b = await loop(engine, "Покупка билетов", participant_user_ids=[99], parent_version_ids=[a["id"]])
    assert (await compare())[UID] == (b["id"],)
    args = dict(
        chat_id=CID,
        action="merge",
        target_ids=[a["id"], b["id"]],
        statement="Встреча и билеты",
        evidence_msg_ids=[3],
    )
    with pytest.raises(VersionConflictError):
        await engine.apply_story_mutation(**args, expected_versions=[1, 2])
    await compare()
    merged = await engine.apply_story_mutation(**args, expected_versions=[1, 1])
    iid = merged["id"]
    assert await compare() == {u: (iid,) for u in (77, 88, 99)}
    assert await engine.record_verified_use(turn_id="sent", item_version_id=iid)
    await compare()
    for v, action in enumerate(["update", "supersede", "resolve"], 2):
        changed = await engine.apply_story_mutation(
            chat_id=CID,
            action=action,
            target_ids=[iid],
            expected_versions={iid: v},
            evidence_msg_ids=[v + 2],
            statement=f"Событие {v}",
            salience=9,
        )
        iid = changed["id"]
        index = await compare()
        if action != "resolve":
            assert index[88] == (iid,)
            assert (await one(engine, "SELECT salience FROM memory_items WHERE id=?", iid))[0] == 9
    assert not index
    with pytest.raises(VersionConflictError):
        await engine.apply_story_mutation(
            chat_id=CID, action="resolve", target_ids=[iid], expected_versions=[4], evidence_msg_ids=[6]
        )


async def test_group_portrait_and_delivery_attribution(engine):
    await engine.upsert_portrait(
        chat_id=CID, user_id=UID, portrait="Печёт печенье", dynamic_note="Локальная тайна"
    )
    fed = await engine.recall_system1(
        chat_id=UID, query="Привет", sender_id=UID, extra_peer_chats=[{"chat_id": CID}]
    )
    assert any(p["is_federated"] for p in fed.portraits)
    assert not fed.continuity.dynamic_note and "Локальная тайна" not in str(fed)
    eid = await episode(engine, created_at=time.time() - DAY)
    for _ in range(2):
        s1 = await engine.recall_system1(chat_id=CID, query="Привет", sender_id=UID)
        assert s1.continuity.dynamic_note == "Локальная тайна"
        assert s1.continuity.episodes[0]["id"] == eid
    ev = await engine.get_relationship_event(CID, eid)
    assert ev["used_at"] == ev["recall_count"] == 0
    await engine.db.save_message(CID, 10, 123, "Славик", "", None, "Ньютон бы съел улику", is_bot=True)
    await engine.db.log_chat_feedback(
        chat_id=CID, bot_msg_id=10, actor_user_id=UID, feedback_kind="reaction", emoji="👍"
    )

    async def respond(messages, **kwargs):
        assert ev["summary"] in str(messages) and "Ньютон" in str(messages)
        return {"content": json.dumps({"used_episode_ids": [eid, 99999]})}

    result = await run_chat_afterthought(
        engine.db, engine, SimpleNamespace(chat_complete=respond), CID, force=True
    )
    assert result["applied"]["used_episodes"] == 1
    assert not await record_episode_use(engine, CID, eid, 10)
    ev = await engine.get_relationship_event(CID, eid)
    assert ev["used_at"] > 0 and ev["recall_count"] == 1
    args = dict(kind="inside_joke", salience=7, age_days=1)
    assert score_relationship_event(**args, used_age_hours=0) < score_relationship_event(**args)


async def test_portrait_cursor_restart_and_concurrent_ingress(tmp_path):
    path = tmp_path / "restart.db"
    db = Database(path)
    await db.connect()
    for i in range(1, 10):
        await live(db, i, f"Реплика {i}")
    await db.close()
    db = Database(path)
    await db.connect()
    try:
        engine = MemoryEngine(db)

        async def respond(messages, **kwargs):
            assert "Реплика 14" in str(messages)
            for i in range(15, 19):
                await live(db, i, f"Реплика {i}")
            return {
                "content": '{"portrait":"Увлекается физикой"}',
                "prompt_tokens": 20,
                "completion_tokens": 10,
                "latency_ms": 1,
            }

        memory = MemoryManager(db, SimpleNamespace(chat_complete=respond), memory_engine=engine)
        for i in range(10, 15):
            receipt = await live(db, i, f"Реплика {i}")
            assert receipt.msg_seq - receipt.portrait_cursor == i
            assert await memory.maybe_update_person_portrait(CID, UID, "Имя", "") == (i == 14)
        assert tuple(await one(engine, "SELECT msg_seq,portrait_cursor FROM chat_people_directory")) == (18, 14)
    finally:
        await db.close()


async def test_passive_short_closure_and_relation(engine):
    db = engine.db
    assert not (await db.get_chat(CID))["allow_proactive"]
    await live(db, 1, "Привет", uid=88)
    await db.set_setting(f"bg_observer_cursor_{CID}", "1")
    iid = (await loop(engine))["id"]
    eid = await episode(engine, unresolved_note="Как с экзаменом?")
    await live(db, 2, "Ещё сдаю")
    await db.update_message_text(CID, 2, "Всё, сдал!", edit_ts=time.time())

    async def respond(messages, **kwargs):
        text = str(messages)
        assert "Всё, сдал!" in text and "Как с экзаменом?" in text and "Завтра экзамен" in text
        assert "88" in text and "note_revision" in text
        return {
            "content": json.dumps(
                {
                    "story_mutations": [
                        dict(action="resolve", target_ids=[iid], expected_versions=[1], evidence_msg_ids=[2])
                    ],
                    "resolve_unresolved_notes": [dict(event_id=eid, note_revision=1, evidence_msg_ids=[2])],
                    "relation_updates": [
                        dict(
                            src_uid=77,
                            dst_uid=88,
                            rel_type="friend",
                            status="mutual",
                            epistemic_stance="self_confirmed",
                            msg_id=2,
                        )
                    ],
                }
            )
        }

    out = await run_passive_chat_observer(db, engine, SimpleNamespace(chat_complete=respond), CID)
    assert out["applied"]["resolved_notes"] == out["applied"]["resolved_open_loops"] == 1
    assert (await one(engine, "SELECT story_state FROM memory_items WHERE id=?", iid))[0] == "resolved"
    assert (
        await one(engine, "SELECT content_rev FROM memory_evidence WHERE item_version_id=? AND msg_id=2", iid)
    )[0] == 2
    ev = await engine.get_relationship_event(CID, eid)
    assert ev["resolved_at"] and ev["resolved_by_msg_id"] == 2 and ev["note_revision"] == 2
    assert await episode(engine, unresolved_note="Теперь защита") == eid
    assert not await engine.resolve_relationship_unresolved_note(
        chat_id=CID, event_id=eid, expected_note_revision=1
    )
    ev = await engine.get_relationship_event(CID, eid)
    assert ev["note_revision"] == 3 and ev["unresolved_note"] == "Теперь защита" and not ev["resolved_at"]
    assert (await one(engine, "SELECT epistemic_stance FROM entity_relations"))[0] == "self_confirmed"
    args = dict(chat_id=CID, src_key="u:77", dst_key="u:88", rel_type="friend")
    assert (await upsert_relation(engine, **args, status="vetoed_by_target", actor_uid=88))["ok"]
    assert (await upsert_relation(engine, **args, status="canon", actor_uid=77))["blocked_by_veto"]


@pytest.mark.parametrize("mode", ["branch", "history"])
async def test_shadow_reopens_before_closure(engine, mode):
    db = engine.db
    await live(db, 1, "Подготовка")
    iid = (await loop(engine, source_msg_id=1))["id"]
    eid = await episode(engine, unresolved_note="Экзамен")
    ts = time.time()
    await live(db, 2, "Сдал", ts)
    await engine.apply_story_mutation(
        chat_id=CID, action="resolve", target_ids=[iid], expected_versions=[1], evidence_msg_ids=[2]
    )
    await engine.resolve_relationship_unresolved_note(
        chat_id=CID, event_id=eid, expected_note_revision=1, resolved_by_msg_id=2
    )
    branch = create_shadow_branch(db.path)
    path = (
        branch.base_db_path
        if mode == "history"
        else branch.prepare_case_db(case_key="before", chat_id=CID, origin_msg_id=2, context_mode="at_msg_id")[
            "case_db_path"
        ]
    )
    with sqlite3.connect(path) as conn:
        if mode == "history":
            cut_history(conn, dict(chat_id=CID, origin_msg_id=2, origin_ts=ts, sender_id=UID))
        assert conn.execute(
            "SELECT unresolved_note,note_revision,resolved_at,resolved_by_msg_id FROM relationship_events"
        ).fetchone() == ("Экзамен", 1, 0, 0)
        assert conn.execute(
            "SELECT status,story_state,version_num,last_activity_at<? FROM memory_items", (ts,)
        ).fetchone() == ("active", "open", 1, 1)
        assert not conn.execute("SELECT 1 FROM memory_evidence WHERE msg_id=2").fetchone()
    assert (await engine.get_relationship_event(CID, eid))["resolved_by_msg_id"] == 2


async def test_backfill_twice_and_source_replay(engine):
    for index in range(3):
        await loop(engine, f"История {index}", authored_at=100, source_msg_id=index + 1)
    await episode(engine)
    await engine.conn.executescript("""
        UPDATE memory_items SET last_confirmed_at=CASE id WHEN 1 THEN 110 ELSE 0 END,
            status=CASE id WHEN 2 THEN 'archived' ELSE 'active' END,
            superseded_by_id=CASE id WHEN 3 THEN 1 END;
        ALTER TABLE memory_items DROP COLUMN story_state;
        ALTER TABLE memory_items DROP COLUMN last_activity_at;
        ALTER TABLE entity_relations DROP COLUMN epistemic_stance;
        ALTER TABLE relationship_events DROP COLUMN resolved_at;
        ALTER TABLE relationship_events DROP COLUMN resolved_by_msg_id;
        ALTER TABLE relationship_events DROP COLUMN note_revision;
        ALTER TABLE relationship_events DROP COLUMN used_at;
    """)
    for _ in range(2):
        engine = MemoryEngine(engine.db)
        await engine.ensure_schema()
        cur = await engine.conn.execute("SELECT story_state,last_activity_at FROM memory_items ORDER BY id")
        assert list(map(tuple, await cur.fetchall())) == [("open", 110), ("unknown", 100), ("unknown", 100)]
        assert tuple(
            await one(
                engine, "SELECT resolved_at,resolved_by_msg_id,note_revision,used_at FROM relationship_events"
            )
        ) == (0, 0, 1, 0)
        assert not await one(
            engine, "SELECT 1 FROM pragma_table_info('memory_items') WHERE name='availability_tier'"
        )
    replay = await loop(engine, "Иная формулировка", source_msg_id=1)
    assert replay["deduped"] and replay["id"] == 1
    assert (await loop(engine, "История 0"))["deduped"]
    assert tuple(
        await one(engine, "SELECT last_activity_at,last_confirmed_at FROM memory_items WHERE id=1")
    ) == (110, 110)


async def test_afterthought_batch_scope_aliases_and_missing_evidence(engine):
    db = engine.db
    iid = (await loop(engine))["id"]
    for u in range(90, 100):
        await engine.upsert_memory_item(
            chat_id=CID, family="atomic", kind="open_loop", subject_user_id=u, statement=f"Чужой сюжет {u}"
        )
    eid = await episode(engine, unresolved_note="Результат экзамена")
    await db.conn.executemany(
        "INSERT INTO entity_aliases(chat_id,alias_norm,user_id,valid_from) VALUES(?,?,?,1)",
        [(CID, "учитель", 88), (CID, "тёзка", 89), (CID, "тёзка", 90)],
    )
    await db.conn.commit()
    await db.save_message(CID, 10, 123, "Славик", "", None, "Как дела?", is_bot=True)
    await live(db, 11, "Всё, сдал!")
    await db.log_chat_feedback(
        chat_id=CID, bot_msg_id=10, actor_user_id=UID, feedback_kind="reply", followup_msg_id=11
    )

    async def respond(messages, **kwargs):
        text = messages[-1]["content"]
        assert "Завтра экзамен" in text and "Чужой сюжет" not in text
        assert "учитель" in text and "тёзка" not in text
        return {
            "content": json.dumps(
                {
                    "resolve_open_loops": [
                        iid,
                        {"id": iid, "expected_version": 1},
                        {"id": iid, "expected_version": 2, "evidence_msg_ids": [11]},
                        {"id": iid, "expected_version": 1, "evidence_msg_ids": [11]},
                    ],
                    "resolve_unresolved_notes": [
                        {"event_id": eid, "note_revision": 1, "evidence_msg_ids": [1000]},
                        {"event_id": eid, "note_revision": 1, "evidence_msg_ids": [11]},
                    ],
                    "relation_updates": [
                        {"src_uid": UID, "dst_uid": 88, "msg_id": 11, "epistemic_stance": "observed"},
                        {"src_uid": UID, "dst_uid": 89, "msg_id": 11},
                    ],
                }
            )
        }

    result = await run_chat_afterthought(db, engine, SimpleNamespace(chat_complete=respond), CID, force=True)
    assert result["applied"]["rejected"] == 4
    assert result["applied"]["resolved_notes"] == result["applied"]["resolved_open_loops"] == 1
    assert tuple(await one(engine, "SELECT count(*),epistemic_stance FROM entity_relations")) == (1, "observed")


async def test_observer_note_only_epoch_change_and_concurrent_note(engine):
    db = engine.db
    eid = await episode(engine, unresolved_note="Жду отчёт")
    await live(db, 2, "Починил прод")

    async def respond(messages, **kwargs):
        assert "Починил прод" in str(messages)
        await db.conn.execute(
            "INSERT INTO memory_epochs(chat_id,user_id,epoch,updated_at) VALUES(?,?,1,1)", (CID, UID)
        )
        await db.conn.commit()
        return {
            "content": json.dumps(
                {"resolve_unresolved_notes": [{"event_id": eid, "note_revision": 1, "evidence_msg_ids": [2]}]}
            )
        }

    result = await run_passive_chat_observer(db, engine, SimpleNamespace(chat_complete=respond), CID)
    assert result["skipped"] == "epochs_changed"
    assert (await engine.get_relationship_event(CID, eid))["unresolved_note"] == "Жду отчёт"

    async def concurrent(messages, **kwargs):
        assert await episode(engine, unresolved_note="Теперь нужен релиз") == eid
        return {
            "content": json.dumps(
                {"resolve_unresolved_notes": [{"event_id": eid, "note_revision": 1, "evidence_msg_ids": [2]}]}
            )
        }

    result = await run_passive_chat_observer(db, engine, SimpleNamespace(chat_complete=concurrent), CID)
    assert result["applied"]["rejected"] == 1
    assert (await engine.get_relationship_event(CID, eid))["unresolved_note"] == "Теперь нужен релиз"


async def test_shadow_msg_id_without_time_and_privacy_cleanup(engine):
    await live(engine.db, 1, "План")
    iid = (await loop(engine, source_msg_id=1))["id"]
    eid = await episode(engine, unresolved_note="Новая заметка")
    await live(engine.db, 3, "Готово")
    await engine.apply_story_mutation(
        chat_id=CID,
        action="update",
        target_ids=[iid],
        expected_versions=[1],
        evidence_msg_ids=[3],
        statement="Продолжение",
    )
    await engine.resolve_relationship_unresolved_note(
        chat_id=CID, event_id=eid, expected_note_revision=1, resolved_by_msg_id=3
    )
    branch = create_shadow_branch(engine.db.path)
    path = branch.prepare_case_db(case_key="cut", chat_id=CID, origin_msg_id=2, context_mode="at_msg_id")[
        "case_db_path"
    ]
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT statement,story_state FROM memory_items").fetchall() == [
            ("Завтра экзамен по физике", "open")
        ]
        assert conn.execute("SELECT unresolved_note FROM relationship_events").fetchone() == ("Новая заметка",)
    await engine.forget_user(chat_id=CID, user_id=UID)
    assert not await one(engine, "SELECT 1 FROM continuity_history WHERE event_id=?", eid)
