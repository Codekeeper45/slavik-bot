"""v5.0 Verification Suite: HuntYourMind Soul, True Multi-Turn Anti-Echo,
Subjective Person Portraits, Experience Journal, Reflector, Sleep Cycle & Web API."""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient

from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.memory import MemoryManager, build_multiturn_messages
from slavik_bot.persona import (
    DEFAULT_PERSONAS,
    SLAVIK_DEEP_PROMPT,
    build_dynamic_context_block,
    build_static_system_prompt,
    format_relationship_vector,
)
from slavik_bot.tools import TOOL_SCHEMAS, ToolContext, ToolExecutor
from slavik_bot.vector_memory import HybridVectorMemory
from slavik_bot.web_panel import create_app


class _FakeLLM:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.calls: list[dict] = []

    async def chat_complete(self, messages, **kw):
        self.calls.append({"messages": messages, **kw})
        sk = str(kw.get("session_key") or "")
        if sk == "portrait_update":
            content = json.dumps({
                "portrait": "Творческий перфекционист, фанат миростроения; придумывает кучу концептов, но сам признаёт что довести до релиза тяжелее.",
                "debate_style": "Спорит спокойно и образно, уважает конкретику по сути идей.",
                "dynamic_note": "Обсуждали его концепт игры и механики; тон дружеский.",
                "respect": 5,
                "trust": 4,
                "friction": 1,
            }, ensure_ascii=False)
        elif sk.startswith("reflect_"):
            content = json.dumps({
                "worth_saving": True,
                "scope": "global",
                "episode_type": "correction",
                "situation": "Embro поймал меня на повторе той же шутки про пересадку мозгов дважды за 15 секунд.",
                "lesson": "Если уже отыграл метафору в прошлом ответе, в следующем ходу иду дальше и меняю угол — никогда не пережёвываю ту же шутку.",
                "salience": 9,
                "portrait_nudge": {"dynamic_note": "Embro жёстко и по делу указал на самоповтор", "respect_delta": 1, "trust_delta": 0, "friction_delta": 0},
            }, ensure_ascii=False)
        elif sk == "sleep_consolidate":
            content = json.dumps({
                "archive_ids": [1, 3],
                "merged_lessons": [{
                    "episode_type": "insight",
                    "situation": "Объединение повторяющихся уроков о краткости",
                    "lesson": "Держу короткий сухой ритм и никогда не пережёвываю старые образы.",
                    "salience": 8,
                }],
            }, ensure_ascii=False)
        else:
            content = "ok"
        return {
            "content": content,
            "model": "mock-aux",
            "prompt_tokens": 100,
            "completion_tokens": 50,
            "cached_tokens": 0,
            "latency_ms": 10,
        }

    async def embed_texts(self, texts, dimensions=768):
        # Deterministic simple keyword vector for testing without network
        out = []
        for t in texts:
            v = [0.0] * dimensions
            for tok in (t or "").lower().split():
                h = abs(hash(tok[:5])) % dimensions
                v[h] += 1.0
            out.append(v)
        return out


def test_1_soul_prompt_and_schemas():
    p_slavik = next(p for p in DEFAULT_PERSONAS if p["id"] == "slavik")
    assert p_slavik["temperature"] == 1.0
    low = SLAVIK_DEEP_PROMPT.lower()
    # Zero canned parrot scripts
    for bad in ("ого, детектив проснулся", "что ты меня тут унижаешь", "я харизмой беру", "буквы платные"):
        assert bad not in low, f"Parrot script still present: {bad}"
    # Privacy intact
    for priv in ("ворзел", "буча", "мариупол", "киев", "общаг", "интисар", "васил", "психиатр", "надув", "груш", "стопы"):
        assert priv not in low, f"Private word leaked: {priv}"
    assert "НИКОГДА не говори «хз / не знаю / не помню" in SLAVIK_DEEP_PROMPT
    assert "ЛАТЕНТНЫЙ ВНУТРЕННИЙ МИР" in SLAVIK_DEEP_PROMPT
    static_sys = build_static_system_prompt(p_slavik, {"allow_stickers": 1}, [])
    assert len(static_sys) <= 18500
    ts_len = len(json.dumps(TOOL_SCHEMAS, ensure_ascii=False))
    assert ts_len < 31500, f"TOOL_SCHEMAS={ts_len} >= 31500"
    print(f"[PASS 1] Soul v5.0 prompt ({len(static_sys)} chars) + TOOL_SCHEMAS ({ts_len} < 31500)")


def test_2_multiturn_anti_echo():
    now = time.time()
    recent = [
        {"msg_id": 1, "sender_id": 1529155574, "sender_name": "Embro", "sender_username": "Embir1", "text": "какой ты податливый славик, я это поправлю", "is_bot": 0, "ts": now - 60},
        {"msg_id": 2, "sender_id": 6783932220, "sender_name": "Славик", "sender_username": "slavik_sweet", "text": "Меня только что помиловали, дай минуту пожить", "is_bot": 1, "ts": now - 50},
        {"msg_id": 3, "sender_id": 6783932220, "sender_name": "Славик", "sender_username": "slavik_sweet", "text": "А то «поправлю» звучит как пересадка мозгов", "is_bot": 1, "ts": now - 49},
        {"msg_id": 4, "sender_id": 1529155574, "sender_name": "Embro", "sender_username": "Embir1", "text": "как ты догадался", "reply_to_msg_id": 3, "is_bot": 0, "ts": now - 10},
    ]
    msgs, tail_ids = build_multiturn_messages(
        static_sys="SYS_PREFIX",
        dyn_ctx="DYN_CTX",
        recent=recent,
        sender_name="Embro",
        msg_id=4,
        trigger_text="как ты догадался",
        owner_id=1529155574,
    )
    roles = [m["role"] for m in msgs]
    assert roles == ["system", "user", "assistant", "user"], f"Bad role sequence: {roles}"
    assert " || " in msgs[2]["content"] and "Славик (ты)" not in msgs[2]["content"], f"Bad assistant content: {msgs[2]}"
    assert tail_ids == {1, 2, 3, 4}
    assert "как ты догадался" in msgs[-1]["content"]
    print(f"[PASS 2] True multi-turn alternation {roles} (consecutive bot burst joined cleanly without prefix)")


async def test_3_portraits_isolation_and_privacy():
    with tempfile.TemporaryDirectory() as td:
        db = Database(Path(td) / "t.db")
        await db.connect()
        try:
            settings = Settings(db_path=Path(td) / "t.db", cache_dir=Path(td) / "c", owner_id=1529155574)
            llm = _FakeLLM(settings)
            mem = MemoryManager(db, llm)

            await db.upsert_chat(-1001, title="ChatA", username="", chat_type="group")
            await db.upsert_chat(-1002, title="ChatB", username="", chat_type="group")
            for i in range(6):
                await db.save_message(-1001, i + 1, 555, "Nayne", "nayne", None, f"Делаю концепт игры #{i}", ts=time.time() - 100 + i)
            ok = await mem.maybe_update_person_portrait(-1001, 555, "Nayne", "nayne", owner_id=settings.owner_id, force=True)
            assert ok is True
            p_a = await db.get_person_portrait(-1001, 555)
            p_b = await db.get_person_portrait(-1002, 555)
            assert p_a and "миростроения" in p_a["portrait"] and p_a["respect"] == 5
            assert p_b is None, "Cross-chat portrait leak!"

            # Owner portrait lives globally at chat_id=0 and is accessible from any chat via get_chat_portraits
            await db.upsert_person_portrait(0, settings.owner_id, display_name="Embro", username="Embir1", portrait="Любит спорить до сути", respect=9, trust=9)
            ports_b = await db.get_chat_portraits(-1002, [settings.owner_id, 555], owner_id=settings.owner_id)
            assert settings.owner_id in ports_b and 555 not in ports_b

            # Dynamic context renders living portrait + experiences cleanly
            dyn = build_dynamic_context_block(
                chat={"chat_id": -1001, "title": "ChatA", "chat_type": "group"},
                owner_id=settings.owner_id, owner_username="Embir1",
                sender_id=555, sender_name="Nayne", sender_username="nayne",
                summary_row={}, dossiers=[], matched_lore=[],
                person_portraits={555: p_a},
                experiences=[{"chat_id": 0, "episode_type": "correction", "situation": "Тест", "lesson": "Не повторяй метафору дважды"}],
            )
            assert "В твоих глазах:" in dyn and "миростроения" in dyn
            assert "ТВОЙ ОПЫТ И УРОКИ" in dyn and "Не повторяй метафору дважды" in dyn

            # Privacy forget_user_in_chat MUST wipe portrait too!
            await db.forget_user_in_chat(-1001, 555)
            assert await db.get_person_portrait(-1001, 555) is None
            print("[PASS 3] Person portraits evolution, strict chat isolation, Embro global portrait, dyn rendering & forget_me wipe")
        finally:
            await db.close()


async def test_4_reflector_experience_sleep_and_tool():
    with tempfile.TemporaryDirectory() as td:
        db = Database(Path(td) / "t.db")
        await db.connect()
        try:
            settings = Settings(db_path=Path(td) / "t.db", cache_dir=Path(td) / "c", owner_id=1529155574)
            llm = _FakeLLM(settings)
            vm = HybridVectorMemory(db, llm)
            mem = MemoryManager(db, llm, vec_mem=vm)

            cid = -10077
            await db.upsert_chat(cid, title="Omni", username="", chat_type="group")
            # 1) Embro critique triggers Post-Episode Reflector -> global lesson + owner portrait dynamic_note!
            exp = await mem.maybe_reflect_episode(
                chat_id=cid,
                sender_id=settings.owner_id,
                sender_name="Embro",
                trigger_text="ты даже тут повторяешься, я это поправлю",
                bot_reply="старые мозги сохрани ахаха",
                recent_msgs=[],
                is_owner=True,
                owner_id=settings.owner_id,
            )
            assert exp and exp["chat_id"] == 0 and exp["episode_type"] == "correction" and exp["salience"] == 9
            own_p = await db.get_person_portrait(0, settings.owner_id)
            assert own_p and "самоповтор" in own_p["dynamic_note"]

            # 2) Agentic memory_store(action="reflect") records insight & nudges target portrait!
            tctx = ToolContext(
                client=None, db=db, llm=llm, memory=mem, quotas=None, sender=None,
                art=None, fish=None, sandbox=None, settings=settings,
                chat={"chat_id": cid, "title": "Omni"}, chat_id=cid, msg_id=10,
                sender_id=settings.owner_id, sender_name="Embro", sender_username="Embir1",
                is_dm=False, vec_mem=vm, is_owner_verified=True,
            )
            ex = ToolExecutor(tctx)
            out_ref = await ex.execute("memory_store", {
                "action": "reflect",
                "title": "Спор про Rust",
                "content": "Вася всегда уходит от фактов в мемы когда проигрывает спор",
                "salience": 8,
            })
            assert "Зафиксировал" in out_ref
            # Semantic recall of chat experience
            rec = await vm.recall_experiences(cid, "спор про Rust мемы", limit=2)
            assert any("Rust" in r["situation"] or "Вася" in r["lesson"] for r in rec), f"Semantic experience recall missed: {rec}"

            # 3) Sleep Cycle compaction when >12 global experiences exist
            for i in range(13):
                await db.add_experience(chat_id=0, episode_type="insight", situation=f"sit {i}", lesson=f"урок {i}", salience=5)
            comp = await mem.consolidate_experiences(0)
            assert comp["archived"] >= 2 and comp["merged"] == 1, f"Sleep cycle failed: {comp}"
            print(f"[PASS 4] Reflector (Embro critique -> global lesson), memory_store(reflect), semantic recall & Sleep Cycle ({comp})")
        finally:
            await db.close()


async def test_5_web_panel_v50_routes():
    with tempfile.TemporaryDirectory() as td:
        db = Database(Path(td) / "t.db")
        await db.connect()
        try:
            settings = Settings(db_path=Path(td) / "t.db", cache_dir=Path(td) / "c", web_panel_token="pw123", owner_id=1529155574)
            fake_bot = SimpleNamespace(
                db=db, llm=_FakeLLM(settings), vec_mem=None,
                memory=None, living=None, art=SimpleNamespace(list_jobs=lambda: []),
                sandbox=SimpleNamespace(list_sessions=lambda: []),
                diag=SimpleNamespace(get_health_summary=lambda: {}),
                skills_forge=SimpleNamespace(list_published_skills=lambda: []),
                me=None, client=None,
            )
            app = create_app(settings, db, fake_bot.llm, fake_bot)
            client = TestClient(app)
            r_login = client.post("/api/login", json={"token": "pw123"})
            assert r_login.status_code == 200
            r_put = client.put("/api/portraits/-1001/777", json={"display_name": "Бобрик", "portrait": "Любит спорить с огнём", "respect": 4, "trust": 3, "friction": 2})
            assert r_put.status_code == 200 and r_put.json()["ok"]
            r_get = client.get("/api/portraits")
            assert any(p["user_id"] == 777 for p in r_get.json())
            r_exp = client.post("/api/experiences", json={"chat_id": 0, "episode_type": "correction", "lesson": "Не сдаваться под троллингом", "salience": 9})
            assert r_exp.status_code == 200 and r_exp.json()["ok"]
            eid = r_exp.json()["id"]
            assert any(e["id"] == eid for e in client.get("/api/experiences").json())
            assert client.delete(f"/api/experiences/{eid}").status_code == 200
            assert client.delete("/api/portraits/-1001/777").status_code == 200
            print("[PASS 5] Web Panel /api/portraits & /api/experiences CRUD verified 100%")
        finally:
            await db.close()


async def main():
    test_1_soul_prompt_and_schemas()
    test_2_multiturn_anti_echo()
    await test_3_portraits_isolation_and_privacy()
    await test_4_reflector_experience_sleep_and_tool()
    await test_5_web_panel_v50_routes()
    print("\nALL 5/5 v5.0 SOUL & EXPERIENTIAL MEMORY TESTS PASSED 100%!")


if __name__ == "__main__":
    asyncio.run(main())
