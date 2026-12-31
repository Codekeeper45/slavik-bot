"""Wave 3. Real SQLite, recorded model decisions, synthetic transport and isolated shadow copies."""

import asyncio
import json
import sqlite3
import time
from dataclasses import FrozenInstanceError
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from slavik_bot.art_pipeline import ArtPipeline
from slavik_bot.background_tasks import slavik_finalize_work_reply
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.flight import save_receipts
from slavik_bot.memory import MemoryManager
from slavik_bot.memory_engine import MemoryEngine
from slavik_bot.memory_engine.afterthought import _credit_replies
from slavik_bot.memory_engine.operational_skills import one, render
from slavik_bot.memory_engine.outcome_window import OutcomeWindow, claimed, save_observation
from slavik_bot.panel.deps import PanelContext
from slavik_bot.panel.routers.recall import build_router
from slavik_bot.prompt_assembler import assemble_chat_messages
from slavik_bot.shadow_bench.branch import create_shadow_branch
from slavik_bot.shadow_bench.history import cut_history
from slavik_bot.tool_domains.schemas import MANAGE_OPERATIONAL_SKILL
from slavik_bot.tools import ToolContext, ToolExecutor

CID, UID, OTHER = -9296, 77, 88
ART = {
    "capability": "generate_art",
    "task_family": "комикс",
    "routing": {"формат": "перевод"},
    "execution": {"текст": "в баблах", "охват": "все страницы"},
}


@pytest.fixture
async def eng(tmp_path):
    db = Database(tmp_path / "wave3.db")
    await db.connect()
    try:
        await db.upsert_chat(CID, title="Комиксы", chat_type="group")
        db.memory_engine = e = MemoryEngine(db)
        await e.skills.ensure_schema()
        yield e
    finally:
        if hasattr(db.memory_engine, "outcome_window"):
            await db.memory_engine.outcome_window.close()
        await db.close()


async def live(e, mid, text="Комикс", uid=UID, thread=7):
    return await e.db.ingest_live_message(CID, mid, uid, "Стрелок", "", None, text, thread_id=thread)


async def store(e, key, **kw):
    return await e.skills.upsert(**{**ART, "chat_id": CID, "actor_uid": UID, "mutation_key": key, **kw})


async def test_atomic_mutations_authority_and_idempotence(eng):
    e = eng
    await live(e, 1)
    await e.db.update_message_text(CID, 1, "В баблах")
    await e.conn.execute("""CREATE TRIGGER fail BEFORE INSERT ON operational_skills
        BEGIN SELECT RAISE(ABORT, 'transaction failure'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        await store(e, "a", source_msg_id=1)
    for name in ("memory_items", "memory_item_people", "memory_evidence", "operational_skills"):
        assert not await one(e.conn, f"SELECT 1 FROM {name}")
    await e.conn.execute("DROP TRIGGER fail")
    await e._load_eligible_bundle(CID)
    a, b = await asyncio.gather(*(store(e, "a", source_msg_id=1) for _ in range(2)))
    assert a["id"] == b["id"] and a["deduped"] != b["deduped"]
    assert tuple(
        await one(
            e.conn,
            """SELECT source_content_rev,content_rev FROM operational_skills
        JOIN memory_evidence USING(item_version_id)""",
        )
    ) == (2, 2)
    assert (await e._load_eligible_bundle(CID)).skill_routes[0]["id"] == a["id"]
    with pytest.raises(PermissionError):
        await store(e, "forged", actor_uid=OTHER, subject_user_id=UID)
    with pytest.raises(PermissionError):
        await store(e, "fake-source", actor_uid=OTHER, source_msg_id=1)
    for operation in (e.skills.supersede, e.skills.revoke):
        with pytest.raises(PermissionError):
            await operation(a["id"], chat_id=CID, actor_uid=OTHER, mutation_key="unauthorized")
    with pytest.raises(PermissionError):
        await e.change_item(item_id=a["id"], op="archive")
    for scope in ("global", "chat"):
        with pytest.raises(PermissionError):
            await store(e, scope, scope=scope)
    g = await store(e, "global", scope="global", is_owner=True)
    with pytest.raises(PermissionError):
        await e.skills.revoke(g["id"], chat_id=CID, actor_uid=UID, mutation_key="no")
    c = await store(e, "chat", scope="chat", chat_authorized=True)
    assert (await one(e.conn, "SELECT share_scope FROM memory_items WHERE id=?", c["id"]))[0] == "local"
    args = {
        "chat_id": CID,
        "actor_uid": UID,
        "mutation_key": "replacement",
        "execution": {"текст": "списком"},
    }
    new = await e.skills.supersede(a["id"], **args)
    assert new["version"] == 2 and (await e.skills.supersede(a["id"], **args))["deduped"]
    latest = await store(e, "up")
    assert latest["version"] == 3
    for again in (False, True):
        revoked = await e.skills.revoke(latest["id"], chat_id=CID, actor_uid=UID, mutation_key="revoke")
        assert revoked["deduped"] is again
    assert [p.scope for p in await e.skill_resolver.resolve(CID, UID)] == ["chat"]
    assert not await one(
        e.conn,
        """SELECT id FROM memory_items LEFT JOIN operational_skills
        ON id=item_version_id WHERE kind='operational_skill' AND item_version_id IS NULL""",
    )


async def test_federation_dm_precedence_and_erasure(eng):
    e = eng
    resolve = e.skill_resolver.resolve
    await store(e, "public")
    assert not await resolve(-17, UID)
    await e.set_federation_link(CID, -17, "linked")
    assert (await resolve(-17, UID))[0].scope == "federated"
    assert not await resolve(-17, OTHER) and not await resolve(OTHER, UID)
    assert (await resolve(UID, UID))[0].scope == "federated"
    await store(e, "private", chat_id=UID, execution={"закрыто": "ЛС"})
    assert "ЛС" in render(await resolve(UID, UID, "art_prompt_master"))
    for cid in (-17, CID):
        assert "ЛС" not in render(await resolve(cid, UID, "art_prompt_master"))
    await store(e, "local", scope="chat", chat_id=-17, chat_authorized=True, actor_uid=OTHER)
    assert (await resolve(-17, UID))[0].scope == "chat"
    await e.forget_user(chat_id=CID, user_id=UID)
    assert not await resolve(CID, UID)
    assert (await resolve(UID, UID))[0].scope == "personal"
    await e.forget_user(chat_id=CID, user_id=UID, all_chats=True)
    assert not await one(
        e.conn,
        """SELECT 1 FROM operational_skills s JOIN memory_items m
        ON m.id=s.item_version_id WHERE m.subject_user_id=?""",
        UID,
    )


@pytest.mark.parametrize("path", ["branch", "history"])
async def test_shadow_rolls_back_revoke_and_future_sources(eng, path):
    await live(eng, 1)
    old = await store(eng, "old", source_msg_id=1)
    origin = await live(eng, 2)
    await eng.skills.revoke(old["id"], chat_id=CID, actor_uid=UID, source_msg_id=2, mutation_key="r")
    await store(eng, "other", task_family="file", source_msg_id=2)
    branch = create_shadow_branch(eng.db.path)
    target = (
        branch.base_db_path
        if path == "history"
        else branch.prepare_case_db(case_key="w3", chat_id=CID, origin_msg_id=2, context_mode="at_msg_id")[
            "case_db_path"
        ]
    )
    with sqlite3.connect(target) as con:
        if path == "history":
            cut_history(
                con, {"chat_id": CID, "origin_msg_id": 2, "origin_ts": origin.message_ts, "sender_id": UID}
            )
        assert con.execute("SELECT item_version_id FROM operational_skills").fetchall() == [(old["id"],)]
        assert con.execute("SELECT id,status FROM memory_items").fetchall() == [(old["id"], "active")]
    assert (await one(eng.conn, "SELECT count(*) FROM operational_skills"))[0] == 3


def manager(e, fn):
    llm = SimpleNamespace(chat_complete=AsyncMock(side_effect=fn), settings=Settings())
    return MemoryManager(e.db, llm, memory_engine=e)


async def test_9296_migration_caller_master_finalizer_and_no_quote_credit(eng):
    e = eng
    await live(e, 9296, "Переведи комикс")
    for iid, uid, statement in [
        (36994, UID, "Перед сдачей перечитываю все страницы"),
        (37049, 0, "Проверю готовый результат на картинке"),
    ]:
        await e.conn.execute("UPDATE sqlite_sequence SET seq=? WHERE name='memory_items'", (iid - 1,))
        await e.conn.execute(
            "INSERT INTO sqlite_sequence(name,seq) SELECT 'memory_items',? WHERE NOT EXISTS "
            "(SELECT 1 FROM sqlite_sequence WHERE name='memory_items')",
            (iid - 1,),
        )
        await e.conn.commit()
        row = await e.upsert_memory_item(
            chat_id=CID,
            family="experience",
            kind="lesson",
            statement=statement,
            subject_user_id=uid,
            source_msg_id=9296,
            salience=9,
        )
        assert row["id"] == iid
        assert not await e.record_verified_use(turn_id="before", item_version_id=iid)
    await e.publish_world_snapshot(CID, force=True)

    def model(messages, **kw):
        if kw["session_key"].startswith("skill_migration"):
            return {"content": json.dumps({"skill": ART})}
        if kw["session_key"] == "prompt_master":
            return {"content": json.dumps({"prompt": "comic", "intent": "перевод", "style": "ink"})}
        return {"content": "Готово"}

    mem = manager(e, model)
    assert set(await mem.migrate_operational_skills(is_owner=True)) == {36994, 37049}
    assert not await mem.migrate_operational_skills(is_owner=True)
    snapshot = await one(e.conn, "SELECT world_text FROM memory_snapshots WHERE chat_id=?", CID)
    s1 = await e.recall_system1(chat_id=CID, sender_id=UID, query="переведи")
    for phrase in ("перечитываю", "Проверю готовый", "УРОКИ И ПОПРАВКИ"):
        assert phrase not in snapshot[0] + s1.stable_world_block + s1.rendered_dynamic_block
    caller = await e.skill_resolver.resolve(CID, UID)
    assert "перевод" in render(caller) and "баблах" not in render(caller)
    with pytest.raises(FrozenInstanceError):
        caller[0].version = 9

    def assemble(block):
        return assemble_chat_messages(
            static_sys="стабильно",
            dyn_ctx="",
            recent_msgs=[],
            sender_name="Стрелок",
            msg_id=9296,
            trigger_text="сегодня просто текстом",
            skill_routes=block,
        )

    built = assemble(render(caller))
    frozen = json.dumps(built.messages)
    assert built.prefix_hash == assemble("").prefix_hash and "перевод" in built.messages[-1]["content"]
    pipe = ArtPipeline(db=e.db, llm=mem.llm, sender=None, quotas=None, settings=Settings())
    _, _, defaults = await pipe.art_director_context(
        CID, allow_nsfw=False, order_text="перевод", requester_id=UID
    )
    await pipe.run_prompt_master("комикс", {"chat_id": CID}, "Стрелок", [], lessons=defaults)
    assert "в баблах" in str(mem.llm.chat_complete.call_args.args[0])
    assert "все страницы" in await pipe._art_defaults(CID, UID, False)
    bot = SimpleNamespace(db=e.db, llm=mem.llm, memory_engine=e, settings=Settings())
    await slavik_finalize_work_reply(bot, chat_id=CID, sender_id=UID, work_result="Отправлены 2 файла")
    call = mem.llm.chat_complete.call_args
    assert call.kwargs["session_key"].startswith("finalize_")
    assert "Отправлены 2 файла" in str(call.args[0]) and "в баблах" not in str(call.args[0])
    assert not await _credit_replies(
        e,
        {"used_in_reply": [{"reply_id": 20, "memory_id": 36994, "quote": "все страницы"}]},
        {(20, 36994): ("turn", "все страницы")},
    )
    assert not await e.record_verified_use(turn_id="turn", item_version_id=36994)
    assert (await one(e.conn, "SELECT sum(verified_use_count) FROM memory_items"))[0] == 0
    await store(e, "changed", execution={"текст": "новый вариант"})
    assert frozen == json.dumps(built.messages)


@pytest.mark.parametrize(
    "cap,consumer",
    [
        ("video_director", "video_director"),
        ("browser_agent", "browser_agent"),
        ("background_task", "background_worker"),
        ("python_repl", "sandbox_sdk"),
        ("send_voice", "caller_llm"),
        ("dialogue_format", "caller_llm"),
        ("generate_art", "art_prompt_master"),
    ],
)
async def test_projections(eng, cap, consumer):
    await store(eng, cap, capability=cap)
    resolve = eng.skill_resolver.resolve
    (p,) = await resolve(CID, UID, consumer, topic_id=7)
    assert p.consumer == consumer and p.fields["текст"] == "в баблах"
    assert ("в баблах" in render(await resolve(CID, UID))) == (
        cap in ("send_voice", "dialogue_format", "python_repl")
    )
    assert not await resolve(CID, OTHER, consumer)
    assert not await resolve(CID, UID, consumer, task_family="другое")


async def deliveries(e):
    await live(e, 1, "Перевод, озвучка и файл")
    for mid, kind in [(10, "art"), (11, "tts"), (12, "document")]:
        await save_receipts(
            e.conn,
            CID,
            "t",
            [mid],
            [],
            operation_id=f"op-{kind}",
            requester_id=UID,
            source_msg_id=1,
            delivery_kind=kind,
            target_thread=7,
        )
    await e.conn.commit()


def decision(*mids, op="op-art", **kw):
    return {"content": json.dumps({"skills": [{**ART, **kw, "msg_ids": mids, "operation_id": op}]})}


async def flush(window):
    await asyncio.wait_for(asyncio.gather(*list(window.tasks.values())), 3)


async def test_window_ingress_coalescing_bridge_restart_edit_and_dedup(eng):
    await deliveries(eng)
    responses = iter([decision(13, 14, 15), decision(14, execution={"формат": "отдельный файл"})])
    mem = manager(eng, lambda *a, **kw: next(responses))
    window = OutcomeWindow(eng, mem)
    gate = asyncio.Event()
    assert window.delay == 3
    window._coalesce = gate.wait
    await window.restore()
    assert len(window.by_source[CID, 1]) == len(window.by_requester[CID, 7, UID]) == 3
    for i in range(10000):
        assert not await window.observe(CID, i + 100, 1000 + i % 399, 7, "флуд", 1)
    assert not await window.observe(CID, 20, UID, 8, "В другой теме", 1)
    mem.llm.chat_complete.assert_not_called()
    for mid, text in enumerate(("Не так", "В баблах", "Все страницы"), 13):
        await window.ingress(await live(eng, mid, text), text)
    for consumer in ("caller_llm", "art_prompt_master", "background_worker", "sandbox_sdk"):
        bridge = await eng.skill_resolver.resolve(CID, UID, consumer, topic_id=7)
        assert [p.fields["text"] for p in bridge] == ["Не так", "В баблах", "Все страницы"]
        assert {d["operation_id"] for d in bridge[0].fields["deliveries"]} == {
            "op-art",
            "op-tts",
            "op-document",
        }
    assert not await eng.skill_resolver.resolve(CID, OTHER)
    gate.set()
    await flush(window)
    assert mem.llm.chat_complete.call_count == 1 and not window.pending_events
    assert (await one(eng.conn, "SELECT source_operation_id FROM operational_skills"))[0] == "op-art"
    assert await claimed(eng, CID, [13, 14, 15]) == {13, 14, 15}
    assert not await mem.maybe_reflect_episode(
        chat_id=CID,
        sender_id=UID,
        sender_name="Стрелок",
        msg_id=14,
        trigger_text="В баблах",
        bot_reply="ок",
        recent_msgs=[],
        force=True,
    )
    assert not await save_observation(eng, CID, UID, 14, ART, {UID: (0, 0)})
    assert mem.llm.chat_complete.call_count == 1
    window = OutcomeWindow(eng, mem, delay=0)
    await window.restore()
    assert (CID, 14) in window.by_source
    await eng.db.update_message_text(CID, 14, "Файлом")
    assert not await eng.skill_resolver.resolve(CID, UID)
    assert await window.observe(CID, 14, UID, 7, "Файлом", 2, edited=True)
    await flush(window)
    (revised,) = await eng.skill_resolver.resolve(CID, UID, "art_prompt_master")
    assert revised.version == 2 and revised.fields["формат"] == "отдельный файл"
    assert tuple(
        await one(
            eng.conn,
            """SELECT source_content_rev,content_rev FROM operational_skills
        JOIN memory_evidence USING(item_version_id) WHERE item_version_id=?""",
            revised.skill_id,
        )
    ) == (2, 2)
    assert not await window.observe(CID, 14, UID, 7, "Файлом", 2, edited=True)


async def test_reply_scope_inflight_repeat_failure_and_expiry(eng):
    await deliveries(eng)
    gate, started = asyncio.Event(), asyncio.Event()
    calls = []

    async def model(messages, **kw):
        calls.append(json.loads(messages[-1]["content"]))
        if len(calls) == 1:
            started.set()
            await gate.wait()
            return decision(13, op="op-tts", capability="send_voice")
        if len(calls) == 2:
            return decision(14)
        raise RuntimeError("503")

    mem = manager(eng, model)
    now = time.time()
    window = OutcomeWindow(eng, mem, delay=0, clock=lambda: now)
    await window.restore()
    await window.ingress(await live(eng, 13, "Медленнее", OTHER), "Медленнее", 11)
    await asyncio.wait_for(started.wait(), 1)
    assert not list(window.pending(CID, 7, UID))
    assert [d["operation_id"] for d in calls[0]["events"][0]["deliveries"]] == ["op-tts"]
    await window.ingress(await live(eng, 14, "Все страницы"), "Все страницы", 10)
    assert len(window.tasks) == 1
    gate.set()
    await flush(window)
    assert len(calls) == 2 and len(await eng.skill_resolver.resolve(CID, UID)) == 1
    assert not await one(eng.conn, "SELECT 1 FROM operational_skills WHERE capability='send_voice'")
    await window.ingress(await live(eng, 15, "Имена"), "Имена")
    await flush(window)
    assert "Имена" in render(
        await eng.skill_resolver.resolve(CID, UID, "caller_llm", topic_id=7, capability="send_voice")
    )
    now += 181
    assert not list(window.pending(CID, 7, UID)) and not window.by_requester and not window.by_delivery
    await window.restore()
    assert not window.by_source


async def test_window_erasure_while_model_in_flight(eng):
    await deliveries(eng)

    async def forget(*a, **kw):
        await eng.forget_user(chat_id=CID, user_id=UID)
        return decision(13)

    window = OutcomeWindow(eng, manager(eng, forget), delay=0)
    await window.restore()
    await window.ingress(await live(eng, 13, "Все страницы"), "Все страницы")
    await flush(window)
    assert not window.by_delivery and not list(window.pending(CID, 7, UID))
    assert not await one(eng.conn, "SELECT 1 FROM operational_skills")


def executor(e, **params):
    values = {
        "client": None,
        "db": e.db,
        "llm": None,
        "memory": None,
        "quotas": None,
        "sender": None,
        "art": None,
        "fish": None,
        "sandbox": None,
        "settings": Settings(db_path=e.db.path, owner_id=999),
        "chat": {},
        "chat_id": CID,
        "msg_id": 1,
        "sender_id": UID,
        "sender_name": "Стрелок",
        "memory_engine": e,
        "turn_id": "turn",
    }
    return ToolExecutor(ToolContext(**{**values, **params}))


async def test_live_tool_and_recall_routes(eng):
    await live(eng, 1, "Сохрани мой формат")
    ex = executor(eng)
    name = MANAGE_OPERATIONAL_SKILL["function"]["name"]
    result = await ex.execute_outcome(name, {"action": "upsert", **ART})
    assert result.ok, result.raw_out
    (iid,) = result.side_effects["skill_version_ids"]
    listed = await ex.execute_outcome(name, {"action": "list"})
    assert json.loads(listed.raw_out)["skills"][0]["skill_id"] == iid
    await live(eng, 2, "Забудь то правило, кидай просто текстом")
    ex.ctx.msg_id = 2
    result = await ex.execute_outcome(name, {"action": "revoke", "skill_id": iid})
    assert result.ok and not await eng.skill_resolver.resolve(CID, UID)
    assert not (
        await ex.execute_outcome(name, {"action": "upsert", "scope": "global", "is_owner": True, **ART})
    ).ok
    item = await store(eng, "panel")
    app = FastAPI()
    app.include_router(build_router(PanelContext(ex.ctx.settings, eng.db, None, None, eng)), prefix="/api/v2")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        url = "/api/v2/recall/skills"
        assert not (await client.get(url, params={"chat_id": CID, "user_id": OTHER})).json()["skills"]
        assert (await client.get(url, params={"chat_id": CID, "user_id": UID})).json()["skills"][0][
            "id"
        ] == item["id"]
        assert (await client.delete(f"{url}/{item['id']}", params={"chat_id": CID})).json()["ok"]
    assert not await eng.skill_resolver.resolve(CID, UID)


async def test_direct_voice_override_and_sandbox_preferences(eng):
    v = await store(eng, "v", capability="send_voice", execution={"style": "тихо", "pace": "медленно"})
    await store(eng, "p", capability="python_repl", execution={"format": "pdf"})
    llm = SimpleNamespace(
        gemini_tts=SimpleNamespace(available=False), synthesize_voice_ogg=AsyncMock(return_value=b"audio")
    )
    sandbox = SimpleNamespace(execute=AsyncMock(return_value={"ok": True, "stdout": "ok"}))
    ex = executor(
        eng, llm=llm, sandbox=sandbox, sender=SimpleNamespace(send_file_safe=AsyncMock(return_value=91))
    )
    out = await ex.execute_outcome("send_voice", {"text": "Привет", "pace": "быстро"})
    assert out.ok, out.raw_out
    assert out.side_effects["skill_version_ids"] == [v["id"]]
    assert out.side_effects["applied_parameters"]["pace"] == "быстро"
    assert llm.synthesize_voice_ogg.call_args.kwargs["style"] == "тихо"
    assert (await eng.skill_resolver.resolve(CID, UID, capability="send_voice"))[0].fields[
        "pace"
    ] == "медленно"
    out = await ex.execute_outcome("python_repl", {"code": "print(context['preferences'])"})
    assert out.ok, out.raw_out
    assert sandbox.execute.call_args.kwargs["context"]["preferences"][0]["format"] == "pdf"


async def test_committed_receipts_open_without_restart_and_order_edit(eng):
    await live(eng, 1, "Заказ")
    mem = manager(eng, lambda *a, **kw: decision(1, op="art-A"))
    window = OutcomeWindow(eng, mem, delay=0)
    kinds = ["generate_art", "send_voice", "generate_music", "python_repl", "video_director"]
    ids = list(range(10, 16))
    steps = [
        {"tool": k, "sent_ids": [mid], "operation_id": "art-A" if mid == 10 else f"id-{mid}"}
        for k, mid in zip(kinds, ids)
    ]
    await asyncio.wait_for(
        eng.db.save_turn_trace(
            chat_id=CID,
            user_id=UID,
            trigger_msg_id=1,
            turn_id="turn",
            model="offline",
            sent_msg_ids=ids,
            steps=steps,
            prompt_tokens=0,
            cached_tokens=0,
            completion_tokens=0,
            total_ms=1,
        ),
        2,
    )
    assert {d.kind for d in window.by_delivery.values()} == {*kinds, "dialogue"}
    assert len({d.operation_id for d in window.by_delivery.values()}) == 6
    await eng.db.update_message_text(CID, 1, "Ещё страницы")
    assert await window.observe(CID, 1, UID, 7, "Ещё страницы", 2, edited=True)
    await flush(window)
    assert (await one(eng.conn, "SELECT source_content_rev FROM operational_skills"))[0] == 2
    await eng.db.update_message_text(CID, 1, "Отмена")
    assert not await eng.skill_resolver.resolve(CID, UID)


async def test_three_observers_keep_stories_without_relearning(eng):
    from slavik_bot.memory_engine.afterthought import run_chat_afterthought
    from slavik_bot.memory_engine.bg_observer import run_passive_chat_observer

    await deliveries(eng)
    await eng.db.save_message(CID, 10, 999, "Славик", "", 1, "Комикс", is_bot=True, thread_id=7)
    await eng.db.log_chat_feedback(
        chat_id=CID, bot_msg_id=10, actor_user_id=UID, feedback_kind="reply", followup_msg_id=13
    )
    mem = manager(eng, lambda *a, **kw: decision(13))
    window = OutcomeWindow(eng, mem, delay=0)
    await window.restore()
    await window.ingress(await live(eng, 13, "В баблах"), "В баблах", 10)
    await flush(window)
    payload = {
        "operational_skills": [dict(**ART, msg_id=13), dict(**ART, msg_id=13, extra="again")],
        "lessons": [{"statement": "Перед сдачей проверю результат", "msg_id": 13, "user_id": UID}],
    }

    def respond(messages, **kw):
        assert "[13]" in messages[-1]["content"]
        return {"content": json.dumps(payload)}

    observers = manager(eng, respond)
    for run in (run_chat_afterthought, run_passive_chat_observer):
        result = await run(eng.db, eng, observers.llm, CID, force=True)
        assert result["ok"], result
    assert observers.llm.chat_complete.call_count == 2
    assert (await one(eng.conn, "SELECT count(*) FROM memory_items WHERE family='experience'"))[0] == 1
    assert (await one(eng.conn, "SELECT count(*) FROM operational_skills"))[0] == 1


async def test_reflection_creates_typed_skill_and_direct_action_wins(eng):
    await live(eng, 1, "Готовый перевод в баблах")
    mem = manager(
        eng,
        lambda *a, **kw: {
            "content": json.dumps(
                {"worth_saving": True, "operational_skill": ART, "lesson": "Перед сдачей проверю результат"}
            )
        },
    )
    saved = await mem.maybe_reflect_episode(
        chat_id=CID,
        sender_id=UID,
        sender_name="Стрелок",
        msg_id=1,
        trigger_text="Готовый перевод в баблах",
        bot_reply="Ок",
        recent_msgs=[],
        force=True,
    )
    assert saved["ok"]
    row = await one(eng.conn, "SELECT kind,statement,provenance FROM memory_items")
    assert tuple(row) == ("operational_skill", "generate_art · комикс", "inferred")
    await live(eng, 2, "Теперь просто текстом")
    outcome = await executor(eng, msg_id=2).execute_outcome(
        "manage_operational_skill", {"action": "revoke", "skill_id": saved["id"]}
    )
    assert outcome.ok
    await save_observation(eng, CID, UID, 2, ART, {UID: (0, 0)}, operation="earlier", rev=1)
    assert not await eng.skill_resolver.resolve(CID, UID)
