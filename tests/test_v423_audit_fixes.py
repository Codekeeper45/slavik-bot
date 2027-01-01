"""v42.3: regressions found while reviewing v40.0..v42.2."""
from __future__ import annotations

import asyncio
import base64
import inspect
import random
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from telethon import TelegramClient

from slavik_bot import style_coach
from slavik_bot.db import Database
from slavik_bot.emotion_engine import Appraisal, TurnAffect
from slavik_bot.harness import ToolOutcome
from slavik_bot.llm_base import _IHKDEV_HARD_NSFW_RE, _extract_ihkdev_scan_payload_split
from slavik_bot.memory_engine import MemoryEngine
from slavik_bot.persona import DEFAULT_PERSONAS, NSFW_ONLY_PERSONA_IDS, build_static_system_prompt, shipped_prompt_lines
from slavik_bot.provider_health import ProviderHealth
from slavik_bot.sticker_gif_engine import restore_gif_sources
from slavik_bot.tools import ToolExecutor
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


def test_a_script_that_fails_with_an_open_database_still_exits(tmp_path):
    """On 01.01 the server kept 14 such scripts alive, the oldest since 15.12, one with a 1.5 GB copy of the base in RAM."""
    code = (
        "import asyncio, sys\n"
        "from slavik_bot.db import Database\n"
        "async def main():\n"
        "    await Database(sys.argv[1]).connect()\n"
        "    raise SystemExit(7)\n"
        "asyncio.run(main())\n"
    )
    done = subprocess.run([sys.executable, "-c", code, str(tmp_path / "x.db")], cwd=Path(__file__).parents[1],
                          capture_output=True, timeout=20)
    assert done.returncode == 7


@pytest.mark.asyncio
async def test_a_reader_with_a_running_query_is_not_called_free(tmp_path):
    db = Database(tmp_path / "pool.db")
    await db.connect()
    try:
        slow = "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n WHERE i < 3000000) SELECT COUNT(*) FROM n"
        busy = db.ro_conn
        running = asyncio.create_task(busy.execute(slow))
        await asyncio.sleep(.02)
        assert busy._tx.qsize() == 0 and not running.done()
        picked = {id(db.ro_conn) for _ in range(3 * db.RO_POOL_SIZE)}
        assert id(busy) not in picked and len(picked) == db.RO_POOL_SIZE - 1

        running.cancel()  # a branch that hit its time limit: the query itself goes on
        await asyncio.gather(running, return_exceptions=True)
        assert len(busy.jobs) == 1
        await (await busy.execute("SELECT 1")).fetchone()
        assert len(busy.jobs) == 0 and id(busy) in {id(db.ro_conn) for _ in range(db.RO_POOL_SIZE)}
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_text_search_keeps_to_its_chat_topic_kind_and_dates(tmp_path):
    db = Database(tmp_path / "fts.db")
    await db.connect()
    try:
        await MemoryEngine(db).ensure_schema()

        async def add(ref, text, *, chat=-1, topic=0, kind="msg", ts=100.0):
            if kind == "msg":
                await db.save_message(chat_id=chat, msg_id=ref, sender_id=5, sender_name="A", sender_username="",
                                      text=text, reply_to_msg_id=None, ts=ts, thread_id=topic)
            assert await db.upsert_vec_item(chat_id=chat, thread_id=topic, kind=kind, ref_id=ref, ts=ts, author="A", text=text,
                                            vec_blob=None, dim=0)

        await add(1, "рыжий кот спит на батарее у окна в коридоре")
        await add(2, "кот кот кот")
        await add(3, "кот из соседнего чата", chat=-2)
        await add(4, "кот в другой теме", topic=7)
        await add(5, "кот в сейфе", kind="vault")
        await add(6, "кот из будущего", ts=900.0)
        await add(7, "собака")

        async def found(**kw):
            return [row["ref_id"] for row in await db.fts_search_vec(-1, '"кот"*', **kw)]

        everything = await found()
        assert set(everything) == {1, 2, 4, 5, 6} and everything[0] == 2, "best match first, other chats never"
        assert await found(limit=1) == [2]
        assert set(await found(kinds=["msg"])) == {1, 2, 4, 6}
        assert set(await found(thread_id=7)) == {4, 5}, "the vault belongs to every topic of the chat"
        assert set(await found(start_ts=100.0, end_ts=900.0)) == {1, 2, 4, 5}
        assert await found(kinds=["msg"], thread_id=7, start_ts=50.0, end_ts=200.0) == [4]
        row = (await db.fts_search_vec(-1, '"кот"*', limit=1))[0]
        assert set(row) == {"id", "chat_id", "thread_id", "kind", "ref_id", "ts", "author", "text", "rank"}
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_sticker_search_follows_edits_and_never_hands_out_its_cache(tmp_path):
    db = Database(tmp_path / "st.db")
    await db.connect()
    try:
        for doc, text in ((1, "грустный ёж под дождём"), (2, "весёлый кот")):
            await db.upsert_sticker(doc_id=doc, access_hash=1, file_reference_b64="AA==", pack_short="p", pack_title="P",
                                    alt_emoji="🔥", description=text, mood_tags="", approved=1, vision_done=1)
        hit, = await db.search_stickers(query="ежик под дождем")
        assert hit["doc_id"] == 1
        hit["description"] = "испорчено"
        assert (await db.search_stickers(query="дождем"))[0]["description"] == "грустный ёж под дождём"
        await db.update_sticker_meta(1, "ёж на солнце", "", 1, vision_done=1)
        assert await db.search_stickers(query="дождем") == []
        assert (await db.search_stickers(query="солнце"))[0]["doc_id"] == 1
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_previous_version_of_a_fact_is_found_by_index(tmp_path):
    db = Database(tmp_path / "mem.db")
    await db.connect()
    try:
        await MemoryEngine(db).ensure_schema()
        plan = await db.ro_conn.execute("EXPLAIN QUERY PLAN SELECT statement FROM memory_items p WHERE p.superseded_by_id = 5")
        assert "idx_mem_items_superseded_by" in " ".join(row["detail"] for row in await plan.fetchall())
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_chat_gifs_get_their_message_back_or_are_no_longer_offered(tmp_path):
    """Four days of traces: 5 of 5 chosen GIFs could not be sent, their file_reference had expired with nothing to renew it."""
    db = Database(tmp_path / "gif.db")
    await db.connect()
    try:
        for doc, source in ((11, 0), (12, 0), (13, 700)):
            await db.upsert_saved_gif(doc_id=doc, access_hash=1, file_reference_b64="b2xk", chat_scope=-100, source="chat",
                                      description=f"кот номер {doc}", approved=1, vision_done=1,
                                      source_chat_id=-100 if source else 0, source_msg_id=source)
        asked = []

        class Client:
            async def iter_messages(self, *args, **kwargs):
                bound = inspect.signature(TelegramClient.iter_messages).bind(self, *args, **kwargs)
                asked.append((bound.arguments["entity"], type(bound.arguments["filter"]).__name__))
                now = datetime.now(timezone.utc)
                for mid, doc, age in ((900, 99, 0), (800, 11, 60), (10, 12, 10**7)):  # the last is older than the lost GIFs
                    yield SimpleNamespace(id=mid, date=now - timedelta(seconds=age), document=SimpleNamespace(
                        id=doc, access_hash=2, file_reference=b"fresh", mime_type="video/mp4"))

        assert await restore_gif_sources(Client(), db) == {"found": 1, "gone": 1}
        assert asked == [(-100, "InputMessagesFilterGif")]
        back = await db.get_saved_gif(11)
        assert (back["source_chat_id"], back["source_msg_id"], back["access_hash"]) == (-100, 800, 2)
        assert back["description"] == "кот номер 11" and base64.b64decode(back["file_reference_b64"]) == b"fresh"
        assert {g["doc_id"] for g in await db.search_saved_gifs(query="кот", chat_id=-100)} == {11, 13}
        assert await restore_gif_sources(Client(), db) == {"found": 0, "gone": 0} and len(asked) == 1, "one pass is enough"

        await db.upsert_saved_gif(doc_id=12, access_hash=3, file_reference_b64="bmV3", chat_scope=-100, source="chat",
                                  source_chat_id=-100, source_msg_id=901)
        assert {g["doc_id"] for g in await db.search_saved_gifs(query="кот", chat_id=-100)} == {11, 12, 13}, "posted again"
    finally:
        await db.close()


LATE_ADVICE = ("Смысл: он просит вписать его в список участников, это не про сегодняшнюю картинку.\n"
               "Подача: сразу по делу, без оправданий. Тон сухой.")


@pytest.mark.parametrize("tool,acted", [("chat_read_history", False), ("generate_art", True)])
async def test_late_advice_speaks_about_tone_and_never_after_an_action(tmp_path, monkeypatch, tool, acted):
    """Trace 10138: the picture was already being drawn when late advice came as a user message, cut to its guess about the
    meaning ("asks to be put on a list, not about the picture"). Replayed on the real model: 6 of 6 times it cancelled the picture,
    24 of 24 without that line it did not."""
    db, settings, _chat = await _init_db(tmp_path)
    tools_done, asked = asyncio.Event(), []

    async def chat_complete(messages, **kw):
        base = dict(model=kw["model"], prompt_tokens=1, completion_tokens=1, latency_ms=1, tool_calls=[])
        if str(kw.get("session_key")).startswith("style_coach"):
            await tools_done.wait()
            return dict(base, content=LATE_ADVICE)
        asked.append([(m["role"], str(m.get("content"))) for m in messages])
        if len(asked) > 1:
            return dict(base, content="Готово")
        call = [{"id": "t", "type": "function", "function": {"name": tool, "arguments": "{}"}}]
        return dict(base, content="", tool_calls=call, raw_message=dict(role="assistant", content="", tool_calls=call))

    async def execute(self, name, args, call_id=""):
        tools_done.set()
        await asyncio.sleep(.03)
        return ToolOutcome(name, call_id, True, "1", "1", read_only=self.is_read_only_call(name, args))

    async def snapshot(self):
        return TurnAffect(tool_likely=True, director_needed=True)

    monkeypatch.setattr(ToolExecutor, "execute_outcome", execute)
    monkeypatch.setattr(Appraisal, "snapshot", snapshot)
    try:
        db.v35_mode = "hybrid"
        await db.set_setting("style_coach_enabled", "1")
        await db.set_setting("style_coach_mode", "adaptive")
        bot = _make_light_bot(db, llm=SimpleNamespace(chat_complete=chat_complete), client=_fake_client(), settings=settings,
                              sender=SimpleNamespace(send_burst=_one_message))
        await bot._generate_and_send_reply(
            chat=await db.get_chat(-1009982), chat_id=-1009982, msg_id=303, sender_id=777, sender_name="Энки",
            sender_username="enki", trigger_text="Славик, и меня добавляй", reply_to_id=None, is_dm=False,
        )
    finally:
        await db.close()
    added = [text for role, text in asked[-1][len(asked[0]):] if role == "user"]
    assert not any("список участников" in text for text in added)
    assert [("Тон сухой." in text, "не от участника чата" in text) for text in added] == ([] if acted else [(True, True)])


async def _one_message(client, chat_id, text, **kw):
    return [{"msg_id": 900, "text": text, "clean_text": text}]


@pytest.mark.parametrize("hint,tone", [
    (LATE_ADVICE, "сразу по делу, без оправданий. Тон сухой."),
    ("**Смысл:** подкол.\n\n**Подача:** короткий deadpan", "короткий deadpan"),
    ("Короткий deadpan и точка", "Короткий deadpan и точка"),
    ("Смысл: просит добавить в список", ""),
])
def test_half_of_the_advice_about_delivery(hint, tone):
    assert style_coach.advice_on_delivery(hint) == tone
    for late in (style_coach.post_tool_echo_v35, style_coach.format_style_coach_post_tool_echo):
        assert (tone[:20] in late(hint)) if tone else late(hint) == ""
    long = style_coach.post_tool_echo_v35("Подача: " + "Первая фраза целиком. " * 9 + "а вторую нельзя резать посередине, иначе выйдет обратное")
    assert long.endswith("целиком.]")


async def test_talk_waits_only_for_advice_that_can_arrive():
    """1.8 s on every turn for advice that takes 3-6 s: 34 waits, 4 hints."""
    llm = SimpleNamespace(health=ProviderHealth())
    can = lambda: style_coach.advice_can_arrive(llm, "slow", elapsed_s=.2, wait_s=1.8)
    assert can(), "unknown speed is worth one wait"
    for ms, finished in ((1900, True), (2100, False)):
        style_coach._note_advice_time(llm, "slow", ms, finished=finished)
    assert can()
    for _ in range(3):
        style_coach._note_advice_time(llm, "slow", 4000, finished=False)
    assert not can(), "a cancelled request proves that advice takes longer"
    style_coach._note_advice_time(llm, "slow", 300, finished=False)
    assert not can(), "an early cancel proves nothing"
    for _ in range(4):
        style_coach._note_advice_time(llm, "slow", 1200, finished=True)
    assert can(), "fast again"


async def test_adult_chat_uses_the_chosen_model_and_the_result_is_counted():
    """Advice for 18+ chats went to qwen3.8-max (5 s, a quarter of calls timed out) whatever model was chosen."""
    asked = []

    async def chat_complete(**kw):
        asked.append(kw["model"])
        if len(asked) < 3:
            raise TimeoutError("read timeout")
        return {"content": "Подача: сухо", "model": kw["model"]}

    chosen = "opencode-go/deepseek-v4.1-flash-fast"
    llm = SimpleNamespace(chat_complete=chat_complete, health=ProviderHealth(), custom_base_url="https://x/v1", custom_api_key="k",
                          custom_models=["qwen3.8-max-0902", "deepseek-v4.1-flash-1017", "gemini-4-helium"],
                          settings=SimpleNamespace(opencode_go_api_key="k", cliproxy_api_key=""))
    got = await style_coach.generate_style_coach_hint(llm, chat_id=-1, chat_title="", sender_name="", trigger_text="м", recent_msgs=[],
                                                      model=chosen, allow_nsfw=True)
    assert got["ok"] and asked == [chosen, "custom/deepseek-v4.1-flash-1017", "custom/qwen3.8-max-0902"]
    llm.health.record_model_call(chosen, ok=False, latency_ms=1)
    style_coach._clear_style_model_cooled(llm, chosen)
    assert style_coach.pick_adaptive_fast_coach_model(chosen, llm) == "opencode-go/glm-5.3-flash", "two failures in a row"


@pytest.mark.asyncio
async def test_reading_does_not_wait_behind_the_writer(tmp_path):
    """The panel's telemetry page read for 9-14 s on the only writing connection, and no message could be saved meanwhile."""
    from slavik_bot.history_sync import interior_holes, local_span
    from slavik_bot.telemetry_analytics import compute_benchmark_payload
    from slavik_bot.tool_domains.analytics import run_chat_analytics
    from slavik_bot.visual_identity import focus

    db = Database(tmp_path / "busy.db")
    await db.connect()
    memory = MemoryEngine(db)
    try:
        await db.save_message(-5, 1, 7, "Аня", "anya", None, "первое сообщение")
        await memory.ensure_schema()
        await focus(db, -5, 7, "прогрев")
        release = threading.Event()
        await db.conn.create_function("wait_for_test", 0, lambda: int(release.wait(20)))
        busy = asyncio.create_task(db.conn.execute("SELECT wait_for_test()"))
        reads = {
            "analytics": run_chat_analytics(db, -5, period_label="all"),
            "behavior": db.get_behavior_summary(hours=24),
            "usage": db.get_model_usage_analytics(hours=24),
            "benchmark": compute_benchmark_payload(db),
            "stats": db.get_stats_summary(),
            "reviews": db.list_ai_reviews(),
            "games": db.list_active_games(),
            "span": local_span(db, -5),
            "holes": interior_holes(db, -5),
            "looks": focus(db, -5, 7, "Аня"),
            "lessons": memory.list_active_lessons(-5),
            "unindexed": db.list_unindexed_messages(-5),
        }
        try:
            done = dict(zip(reads, await asyncio.wait_for(asyncio.gather(*reads.values()), 8)))
            assert not busy.done()
        finally:
            release.set()
            await busy
        assert done["analytics"]["total_messages"] == done["span"]["count"] == len(done["unindexed"]) == 1
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_counting_a_chat_does_not_stop_the_event_loop(tmp_path, monkeypatch):
    from slavik_bot.tool_domains import analytics

    db = Database(tmp_path / "count.db")
    await db.connect()
    try:
        await db.save_message(-5, 1, 7, "Аня", "anya", None, "клубника и сметана")
        await db.save_message(-5, 2, 8, "Боря", "borya", 1, "клубника лучше")
        counted_in = []
        real = analytics._summarize_messages
        monkeypatch.setattr(analytics, "_summarize_messages",
                            lambda *a, **kw: counted_in.append(threading.current_thread()) or real(*a, **kw))
        whole = await analytics.run_chat_analytics(db, -5, period_label="all", terms=["клубника"])
        person = await analytics.run_chat_analytics(db, -5, target_user="borya", period_label="all")
        assert threading.main_thread() not in counted_in and len(counted_in) == 2
        assert whole["total_messages"] == 2 and whole["term_counts"]["клубника"]["messages"] == 2
        assert person["user"]["messages"] == 1 and person["social_graph"]["replies_to_top"][0]["count"] == 1
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_associations_reuse_the_reading_but_never_show_what_was_removed_or_changed(tmp_path):
    from slavik_bot.memory_engine.associations import AssociationEngine

    db = Database(tmp_path / "assoc.db")
    await db.connect()
    memory, links = MemoryEngine(db), AssociationEngine()
    try:
        kept = await memory.upsert_memory_item(chat_id=-5, family="atomic", statement="Аня выращивает клубнику на балконе", salience=8)
        gone = await memory.upsert_memory_item(chat_id=-5, family="atomic", statement="Боря продаёт клубнику на рынке", salience=8)
        first = await links._weightiest_memories(memory, -5)
        assert await links._weightiest_memories(memory, -5) is first and len(first) == 2

        # changed behind the engine's back, so its revision is the same and the reading is still reused
        await db.conn.execute("UPDATE memory_items SET status='erased', statement='[удалено]' WHERE id=?", (gone["id"],))
        await db.conn.execute("UPDATE memory_items SET statement='Аня бросила клубнику' WHERE id=?", (kept["id"],))
        await db.conn.commit()
        found = await links.surface_associations(db, memory, -5, trigger_text="клубника", include_self_lore=False)
        assert await links._weightiest_memories(memory, -5) is first
        assert "бросила" in found.block_text and "балконе" not in found.block_text
        assert "рынке" not in found.block_text and "удалено" not in found.block_text

        await memory.upsert_memory_item(chat_id=-5, family="atomic", statement="Вера варит клубничный джем", salience=8)
        assert any("джем" in item["statement"] for item, _, _ in await links._weightiest_memories(memory, -5))
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_liked_replies_and_previous_requests_keep_their_answers(tmp_path):
    from slavik_bot.context_threads import previous_media_request

    db = Database(tmp_path / "short.db")
    await db.connect()
    try:
        now = time.time()
        await db.save_message(-5, 1, 7, "Аня", "anya", None, "нарисуй кота в шляпе", ts=now - 400)
        await db.save_message(-5, 2, 99, "Славик", "slavik", 1, "держи кота, шляпа твоя", is_bot=True, ts=now - 390)
        await db.save_message(-5, 3, 8, "Боря", "borya", None, "а мне собаку нарисуй", ts=now - 300)
        await db.save_message(-5, 4, 99, "Славик", "slavik", 3, "собака уже бежит к тебе", is_bot=True, ts=now - 290)
        await db.save_message(-5, 5, 7, "Аня", "anya", None, "переделай", ts=now - 10)
        for mid in (1, 2):
            await db.conn.execute("UPDATE messages SET reactions_json=? WHERE chat_id=-5 AND msg_id=?", ('[{"emoji": "😂", "count": 3}]', mid))
        await db.conn.commit()
        liked = await db.get_top_liked_bot_replies(-5, limit=3)
        assert [r["msg_id"] for r in liked] == [2]
        found = str(await previous_media_request(db, -5, 7, 0, {"msg_id": 5, "text": "переделай", "reply_to_msg_id": 2}))
        assert "кота в шляпе" in found and "собаку" not in found
    finally:
        await db.close()


def _telegram_with_a_file(data: bytes, *, delay: float = 0.0, fail_at: int = -1):
    """The real Telethon client; only the network call is replaced, and it serves the bytes of one document."""
    from telethon.tl.functions.upload import GetFileRequest
    from telethon.tl.types import Document, MessageMediaDocument
    from telethon.tl.types.storage import FileMp4
    from telethon.tl.types.upload import File
    from telethon.tl.patched import Message

    client = TelegramClient(None, 1, "x")
    asked, now, most = [], [0], [0]

    async def call(sender, request, **_kw):
        assert isinstance(request, GetFileRequest)
        asked.append((request.offset, request.limit))
        now[0] += 1
        most[0] = max(most[0], now[0])
        await asyncio.sleep(delay)
        now[0] -= 1
        if request.offset == fail_at and request.limit == 512 * 1024:
            raise ConnectionError("lost")
        return File(type=FileMp4(), mtime=0, bytes=data[request.offset:request.offset + request.limit])

    client._call = call
    doc = Document(id=5, access_hash=6, file_reference=b"r", date=datetime.now(timezone.utc), mime_type="video/mp4",
                   size=len(data), dc_id=client.session.dc_id, attributes=[])
    message = Message(id=3, peer_id=None, media=MessageMediaDocument(document=doc))
    return client, message, asked, most


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [512 * 1024 * 9, 512 * 1024 * 9 + 777, 512 * 1024 + 1])
async def test_a_big_file_is_downloaded_in_parts_at_once_and_arrives_whole(size):
    from slavik_bot.media_cache import download_media_cached

    data = random.Random(size).randbytes(size)
    client, message, asked, most = _telegram_with_a_file(data, delay=.005)
    assert await download_media_cached(client, message, chat_id=0, msg_id=0, timeout=20) == data
    if size > 1024 * 1024:
        assert most[0] == 4 and sorted(asked) == [(at, 512 * 1024) for at in range(0, size, 512 * 1024)]
    else:
        assert most[0] == 1


@pytest.mark.asyncio
async def test_a_lost_part_falls_back_to_the_ordinary_download():
    from slavik_bot.media_cache import download_media_cached

    data = random.Random(1).randbytes(512 * 1024 * 6)
    client, message, asked, _ = _telegram_with_a_file(data, fail_at=512 * 1024 * 4)
    assert await download_media_cached(client, message, chat_id=0, msg_id=0, timeout=20) == data
    assert (0, 128 * 1024) in asked


@pytest.mark.asyncio
async def test_a_download_that_ran_out_of_time_says_how_much_and_how_long(monkeypatch):
    client, message, *_ = _telegram_with_a_file(b"1" * 3_000_000, delay=30)
    monkeypatch.setattr("slavik_bot.tools.media_download_timeout", lambda *_a, **_k: 5.0)
    monkeypatch.setattr("slavik_bot.project_store.attach_project_messages", _nothing)
    with pytest.raises(RuntimeError, match=r"3\.0 МБ, ждали 5 с при лимите 5 с"):
        await ToolExecutor._download_msg_media(SimpleNamespace(ctx=SimpleNamespace(client=client, chat_id=-5)), message)


async def _nothing(*_a, **_k):
    return None


@pytest.mark.asyncio
@pytest.mark.parametrize("chosen", ["custom/muse-ember-1.1", "opencode-go/muse-ember-1.1"])
async def test_a_clip_goes_only_where_it_is_seen(tmp_path, chosen):
    """01.01: the custom gateway dropped every clip, and the tool reported `observed` over "no video was provided"."""
    import httpx

    from slavik_bot.config import Settings
    from slavik_bot.llm import LLMClient

    clip = tmp_path / "clip.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=160x120:rate=5:duration=2", "-f", "lavfi", "-i",
                    "sine=duration=2", "-pix_fmt", "yuv420p", str(clip)], check=True)
    llm = LLMClient(Settings(db_path=tmp_path / "v.db", custom_llm_base_url="https://custom.test/v1", custom_llm_api_key="k",
                             opencode_go_api_key="oc", openrouter_api_key="", google_genai_api_keys=()))
    asked = []

    async def post(url, *, headers=None, json=None, timeout=None):
        asked.append((url, [part["type"] for part in json["messages"][0]["content"]]))
        return httpx.Response(200, json={"choices": [{"message": {"content": "Цветная таблица, справа бегут цифры."}}]})

    llm._provider_post = post
    llm.transcribe_audio = _nothing
    seen = await llm.video_describe(clip.read_bytes(), model=chosen)
    assert seen["visual_status"] == "observed" and seen["native_video"] and seen["model"] == "opencode-go/muse-ember-1.1"
    assert [(url.split("/v1")[0] == "https://custom.test", kinds) for url, kinds in asked] == [(False, ["text", "file"])]
    assert not llm._cooldown_remaining("custom/muse-ember-1.1"), "the picture model must stay available"


def _executor(db, llm, *, chat_id=-5, sender_id=7, **extra):
    """The real executor on a real base. Only Telegram is made up, and it accepts every file."""
    from slavik_bot.quotas import QuotaManager
    from slavik_bot.tools import ToolContext

    sent = []

    async def send_file_safe(_client, to, file, **_kw):
        sent.append((to, file.getvalue()))
        return 900 + len(sent)

    chat = {"chat_id": chat_id, "enabled": 1, "allow_voice": 1, "allow_art": 1, "allow_stickers": 1}
    ctx = ToolContext(client=None, db=db, llm=llm, memory=None, memory_engine=MemoryEngine(db), quotas=QuotaManager(db, owner_id=1),
                      sender=SimpleNamespace(send_file_safe=send_file_safe), art=SimpleNamespace(), sandbox=None,
                      fish=SimpleNamespace(available=bool(llm.settings.fish_audio_api_key)), settings=llm.settings,
                      chat=chat, chat_id=chat_id, msg_id=50, sender_id=sender_id, sender_name="Аня",
                      is_owner_verified=False, **extra)
    return ToolExecutor(ctx), sent


@pytest.mark.asyncio
async def test_a_chosen_voice_is_used_or_refused_with_the_real_reason(tmp_path, monkeypatch):
    """#9903 waited 5-6 s for a voice nobody asked for and threw it away. Free Edge voices always ended like that."""
    import httpx

    from slavik_bot.config import Settings
    from slavik_bot.llm import LLMClient

    speech = subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=duration=1", "-f", "wav", "-"],
                            check=True, capture_output=True).stdout
    llm = LLMClient(Settings(db_path=tmp_path / "s.db", fish_audio_api_key="f", google_genai_api_keys=("g",), owner_id=1))
    read_by = []

    async def fish(url, **_kw):
        read_by.append("fish")
        return httpx.Response(402, json={"message": "Insufficient Balance"}, request=httpx.Request("POST", url))

    async def gemini(_text, *, voice, **_kw):
        read_by.append("gemini")
        return b"OggS" + b"\0" * 400, voice, "gemini-tts"

    class Edge:
        def __init__(self, _text, voice, **_kw):
            read_by.append(voice)

        async def stream(self):
            yield {"type": "audio", "data": speech}

    llm._http.post, llm.gemini_tts.synthesize_ogg = fish, gemini
    monkeypatch.setattr("edge_tts.Communicate", Edge)
    db = Database(tmp_path / "s.db")
    await db.connect()
    try:
        ex, sent = _executor(db, llm)
        refused = await ex.execute("send_voice", {"text": "раз", "voice_id": "bc8eb8dcdc184763b0a769ee03275724"})
        assert "402" in refused and "fish" in refused and not ex.ctx.last_tool_ok and not sent
        assert set(read_by) == {"fish"}

        ex, sent = _executor(db, llm)
        read_by.clear()
        said = [await ex.execute("send_voice", {"text": text, "voice_id": voice}) for text, voice in (
            ("два", "ru-RU-DmitryNeural"), ("три", "ru-RU-SvetlanaNeural"), ("четыре", "ru-RU-SvetlanaNeural"))]
        assert read_by == ["ru-RU-DmitryNeural", "ru-RU-SvetlanaNeural", "ru-RU-SvetlanaNeural"] and len(sent) == 3
        assert ["same_as_previous_voice=True" in s for s in said] == [False, False, True]

        # nobody chose a voice: the chat still hears something when Fish is down
        ex, sent = _executor(db, llm)
        read_by.clear()
        assert "доставлено" in await ex.execute("send_voice", {"text": "пять"})
        assert read_by[-1] == "gemini" and len(sent) == 1
    finally:
        await db.close()
        await llm.close()


@pytest.mark.asyncio
async def test_a_batch_is_cut_short_only_where_it_would_flood_people(tmp_path):
    """#9909: the fifth of five files a person had asked for in private never came."""
    from slavik_bot.config import Settings
    from slavik_bot.llm import LLMClient

    llm = LLMClient(Settings(db_path=tmp_path / "m.db"))
    db = Database(tmp_path / "m.db")
    await db.connect()
    try:
        for place, allowed in ({"chat_id": -5}, 4), ({"chat_id": 7, "is_dm": True}, 6), ({"chat_id": -5, "project_runtime": object()}, 6):
            ex, _ = _executor(db, llm, **place)
            went = 0
            for _ in range(6):
                try:
                    ex._consume_media_send()
                    went += 1
                except RuntimeError as exc:
                    assert "уже ушло 4" in str(exc)
            assert went == allowed, place
    finally:
        await db.close()
        await llm.close()


@pytest.mark.asyncio
async def test_a_number_in_the_words_is_not_a_message(tmp_path):
    """#9990: "11 голоса" answered with the history of message 11."""
    from slavik_bot.config import Settings
    from slavik_bot.llm import LLMClient

    llm = LLMClient(Settings(db_path=tmp_path / "h.db"))
    db = Database(tmp_path / "h.db")
    await db.connect()
    try:
        await db.save_message(-5, 11, 7, "Аня", "anya", None, "всем привет")
        ex, _ = _executor(db, llm)
        for words, is_message in ("11 голоса", False), ("#11", True), ("11", True), ("msg_id=11", True), ("картинка #11, где она", True):
            found = await ex.execute("recall", {"lane": "artifact_history", "query": words})
            assert ("всем привет" in found) == is_message, (words, found)
    finally:
        await db.close()
        await llm.close()


@pytest.mark.asyncio
async def test_a_group_never_learns_whose_plan_is_unlimited(tmp_path):
    """#10151 told the whole group about "your unlimited plan"."""
    from slavik_bot.config import Settings
    from slavik_bot.llm import LLMClient
    from slavik_bot.quotas import QuotaManager

    llm = LLMClient(Settings(db_path=tmp_path / "q.db"))
    db = Database(tmp_path / "q.db")
    await db.connect()
    try:
        quotas = QuotaManager(db, owner_id=1)
        await db.upsert_chat(-5, "Группа")
        await db.update_chat(-5, daily_msg_limit=0, daily_art_limit=0, art_cooldown_sec=0)
        assert await quotas.format_compact_quota_hint(-5, 1) == ""
        await db.update_chat(-5, daily_msg_limit=50, daily_art_limit=2, strict_hard_limits=1)
        line = await quotas.format_compact_quota_hint(-5, 1)
        assert line.startswith("СТРОГИЙ бюджет чата 0/50") and "осталось 2/2" in line
        ex, _ = _executor(db, llm, sender_id=1)
        for shown in (line, await quotas.format_user_status(-5, 1, "Embro"), await ex.execute("check_my_quota", {})):
            assert "OWNER" not in shown and "безлимит" not in shown, shown
        assert "безлимит" in await quotas.format_compact_quota_hint(1, 1)

        for _ in range(2):
            assert (await quotas.check_and_consume(-5, 7, "art")).allowed
        for person in (1, 8):
            line = await quotas.format_compact_quota_hint(-5, person)
            assert "исчерпан до 00:00" in line and "НЕ вызывай" not in line and "экономь" not in line
    finally:
        await db.close()
        await llm.close()


@pytest.mark.asyncio
async def test_a_picture_order_answers_with_facts_only(tmp_path):
    """The answer named another tool, so five turns spent 34 000 tokens each asking about the order just made."""
    from tests.test_wave1_fixes import _make_ctx

    ex = ToolExecutor(_make_ctx(tmp_path, sender_mock=SimpleNamespace()))
    made = await ex.execute("generate_art", {"prompt": "кот", "participant_names": ["Аня"]})
    assert "аватар Аня" in made and "background_task" not in made and ex.ctx.last_tool_ok
    ex.ctx.art_jobs_spawned_in_turn = 6
    over = await ex.execute("generate_art", {"prompt": "ещё один кот"})
    assert "Заказ не запущен" in over and "предлож" not in over and not ex.ctx.last_tool_ok


def _slow_telegram(chat, *, page=100, delay=0.0, sleep_after=0, sleeps=0.0):
    """Telethon's iter_messages over a made-up chat: a page costs time, and Telegram may impose a long wait."""
    read = []

    async def iter_messages(_chat_id, *, offset_date=None, **_kw):
        for n, m in enumerate(sorted(chat, key=lambda m: -m.id)):
            if offset_date is not None and m.date >= offset_date:
                continue
            if len(read) % page == 0:
                await asyncio.sleep(delay)
            if sleeps and len(read) == sleep_after:
                await asyncio.sleep(sleeps)
            read.append(m.id)
            yield m

    return SimpleNamespace(iter_messages=iter_messages), read


def _said(mid, ts):
    return SimpleNamespace(id=mid, date=datetime.fromtimestamp(ts, timezone.utc), raw_text="привет", media=None, action=None,
                           sender_id=7, sender=SimpleNamespace(first_name="Аня", last_name="", username="anya"),
                           reply_to=None, fwd_from=None)


@pytest.mark.asyncio
async def test_two_tools_asking_for_one_period_read_it_once(tmp_path):
    """#9967: chat_analytics and chat_sql side by side read the same 3 400 messages twice, 35 + 35 s."""
    from slavik_bot.history_sync import ensure_history_coverage

    db = Database(tmp_path / "one.db")
    await db.connect()
    try:
        now = time.time()
        client, read = _slow_telegram([_said(i, now - (900 - i) * 600) for i in range(1, 901)], delay=.03)
        both = await asyncio.gather(*(
            ensure_history_coverage(client, db, -1005, start_ts=now - 7 * 86400, time_budget_sec=20) for _ in range(2)))
        assert sorted(read) == list(range(1, 901)), "every message is read once"
        assert sorted(cov["fetched_from_telegram"] for cov in both) == [0, 900]
        assert all(cov["complete"] and cov["messages_in_period"] == 900 for cov in both)
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_waiting_for_telegram_or_another_reader_stays_within_our_time(tmp_path):
    from slavik_bot.history_sync import _lock_for, ensure_history_coverage

    db = Database(tmp_path / "late.db")
    await db.connect()
    now = time.time()
    chat = [_said(i, now - (400 - i) * 600) for i in range(1, 401)]

    async def cover(client, chat_id):
        began = time.monotonic()
        cov = await ensure_history_coverage(client, db, chat_id, start_ts=now - 7 * 86400, time_budget_sec=5)
        assert time.monotonic() - began < 7
        return cov

    async def telegram_makes_us_wait():
        client, read = _slow_telegram(chat, sleep_after=250, sleeps=60)
        cov = await cover(client, -1006)
        assert len(read) == cov["fetched_from_telegram"] == cov["messages_in_period"] == 250, "what was read is kept"
        assert not cov["complete"] and "time_budget=" in cov["note"] and cov["covered_from"]
        client, read = _slow_telegram(chat)
        cov = await cover(client, -1006)
        assert cov["complete"] and "note" not in cov and sorted(read) == list(range(1, 151)), "goes on from where it stopped"

    async def another_reader_is_busy():
        client, read = _slow_telegram(chat)
        async with _lock_for(-1007):
            cov = await cover(client, -1007)
        assert not read and not cov["complete"] and "другой запрос" in cov["note"]

    try:
        await asyncio.gather(telegram_makes_us_wait(), another_reader_is_busy())
    finally:
        await db.close()


def test_pricing_anomalies_count_dm_delivery_active_time_and_direct_silent():
    from slavik_bot.pricing import evaluate_turn_anomalies

    # #9981: send_dm delivered the photo requested for DM -> NOT heavy_tools_short_reply
    f_dm, _, _ = evaluate_turn_anomalies(
        prompt_tokens=12_000, cached_tokens=9_000, completion_tokens=40,
        total_ms=10_000, llm_ms=4_000, tools_ms=4_000, llm_rounds=3,
        tool_calls_count=3, tool_names=["read_skill", "python_repl", "send_dm"],
        final_text_len=0, sent_media_or_voice=False,
    )
    assert "heavy_tools_short_reply" not in f_dm

    # #9971/#10160: slow pre_steps inflated wall >= 15s on a cheap 0-tool context_ai silent_opt_out
    f_ctx, _, _ = evaluate_turn_anomalies(
        prompt_tokens=4_000, cached_tokens=3_000, completion_tokens=10,
        total_ms=21_000, llm_ms=2_000, tools_ms=0, llm_rounds=1,
        tool_calls_count=0, trigger_kind="context_ai", suppressed_reason="silent_opt_out",
    )
    assert "wasted_autonomy" not in f_ctx

    # #10058: direct message silently dropped with no artifact -> flagged as direct_silent_opt_out
    f_dir, score_dir, eff_dir = evaluate_turn_anomalies(
        prompt_tokens=4_000, cached_tokens=3_000, completion_tokens=10,
        total_ms=3_000, llm_ms=2_000, tools_ms=0, llm_rounds=1,
        tool_calls_count=0, trigger_kind="direct", suppressed_reason="silent_opt_out",
    )
    assert "direct_silent_opt_out" in f_dir
    assert "direct_silent_opt_out" in eff_dir["anomalies"]["execution_review"]
    assert score_dir >= 20


@pytest.mark.asyncio
async def test_audit_receipts_retries_once_and_records_missing_ids(monkeypatch):
    from slavik_bot import turn_context as tc

    async def _no_sleep(_sec):
        return None

    monkeypatch.setattr(tc.asyncio, "sleep", _no_sleep)
    target = SimpleNamespace(topic=0, reply=None)

    # First read lags behind Telegram replication, second returns the message -> ok=True
    msg = SimpleNamespace(id=50058, chat_id=-1001, reply_to_msg_id=None, reply_to=None)
    calls = {"n": 0}

    async def _laggy_get(chat_id, ids):
        calls["n"] += 1
        return [None] if calls["n"] == 1 else [msg]

    ev_ok = await tc.audit_receipts(SimpleNamespace(get_messages=_laggy_get), -1001, [50058], target)
    assert ev_ok["ok"] is True and calls["n"] == 2

    # Permanently missing -> explicit objective facts instead of mute ok=None
    async def _always_none(chat_id, ids):
        return [None for _ in ids]

    ev_miss = await tc.audit_receipts(SimpleNamespace(get_messages=_always_none), -1001, [50058], target)
    assert ev_miss["ok"] is None
    assert ev_miss["reason"] == "not_found_after_send"
    assert ev_miss["missing_ids"] == [50058]


@pytest.mark.asyncio
async def test_audio_stt_reports_nonzero_latency_ms():
    from slavik_bot.config import Settings
    from slavik_bot.llm import LLMClient

    llm = LLMClient(Settings(google_genai_api_keys=("fake-key",)))
    recorded = []
    llm._dispatch_usage = lambda **kw: recorded.append(kw)

    class _Resp:
        status_code = 200
        def json(self):
            return {
                "candidates": [{"content": {"parts": [{"text": "привет мир"}]}}],
                "usageMetadata": {"promptTokenCount": 120, "candidatesTokenCount": 8},
            }

    async def _fake_post(*_a, **_kw):
        await asyncio.sleep(0.015)
        return _Resp()

    llm._http.post = _fake_post
    try:
        txt = await llm._transcribe_gemini_direct(b"OggS" + b"\x00" * 64)
        assert txt == "привет мир"
        assert len(recorded) == 1 and recorded[0]["subsystem"] == "audio"
        assert isinstance(recorded[0].get("latency_ms"), int) and recorded[0]["latency_ms"] >= 10
    finally:
        await llm.close()


@pytest.mark.asyncio
async def test_gallery_dl_strips_secret_env_vars(monkeypatch):
    from slavik_bot import web_fetcher as wf

    captured = {}

    async def _allow_url(_url):
        return None

    class _FakeProc:
        async def communicate(self):
            return b"", b"no files"

    async def _fake_exec(*cmd, **kw):
        captured["env"] = kw.get("env")
        captured["stdin"] = kw.get("stdin")
        captured["start_new_session"] = kw.get("start_new_session")
        return _FakeProc()

    monkeypatch.setenv("CLIPROXY_API_KEY", "super-secret-token")
    monkeypatch.setenv("WEB_PANEL_TOKEN", "panel-secret")
    monkeypatch.setattr(wf, "assert_public_url", _allow_url)
    monkeypatch.setattr(wf.shutil, "which", lambda _n: "/usr/bin/gallery-dl")
    monkeypatch.setattr(wf.Path, "is_file", lambda self: True)
    monkeypatch.setattr(wf.asyncio, "create_subprocess_exec", _fake_exec)

    res = await wf.download_gallery_items("https://example.com/art/1")
    assert res["ok"] is False
    assert isinstance(captured["env"], dict)
    assert "CLIPROXY_API_KEY" not in captured["env"]
    assert "WEB_PANEL_TOKEN" not in captured["env"]
    assert captured["start_new_session"] is True

