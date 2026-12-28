"""Tests for v12.3.0: Search 2.0, Search Working Memory sliding window,
Controlled Self-Evolution + Dream discoveries, DYNAMIC LEVEL & Speech Freshness Tracker."""
from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from slavik_bot.db import Database
from slavik_bot.memory import name_match_score
from slavik_bot.memory_engine.dream import verify_dream_output
from slavik_bot.memory_engine.engine import MemoryEngine
from slavik_bot.memory_engine.evolution import (
    change_evolution_entry,
    format_self_evolution_block,
    list_evolution_entries,
    open_evolution_entry,
    upsert_evolution_entry,
)
from slavik_bot.persona import (
    DEFAULT_PERSONAS,
    build_dynamic_context_block,
    build_static_system_prompt,
)
from slavik_bot.search_notebook import (
    build_day_clusters,
    format_day_clusters_block,
    format_search_notebook_block,
    hydrate_reply_parents,
    list_findings_for_dream,
    list_recent_findings,
    mark_finding_promoted,
    open_search_finding,
    phonetic_lat,
    phonetic_match_score,
    record_search_finding,
    resolve_chat_person,
    sync_people_directory_from_db,
    upsert_person,
)
from slavik_bot.style_coach import build_style_coach_context
from slavik_bot.tool_domains.memory_agency import handle_memory_tool
from slavik_bot.tool_domains.schemas import TOOL_SCHEMAS
from slavik_bot.tools import ToolContext, ToolExecutor


def _make_ctx(db: Database, eng: MemoryEngine, cid: int, msg_id: int = 767686, client=None) -> ToolContext:
    return ToolContext(
        client=client, db=db, llm=None, memory=None, quotas=None, sender=None, art=None, fish=None, sandbox=None,
        settings=SimpleNamespace(owner_id=1529155574, bot_name="Славик", db_path=Path(db.path)),
        chat={"chat_id": cid, "username": "TosterScriptChat", "allow_tg_links": 1},
        chat_id=cid, msg_id=msg_id, sender_id=1529155574, sender_name="Embro", sender_username="Embir1",
        is_dm=False, memory_engine=eng, is_owner_verified=True,
    )


def test_phonetic_matching_and_anti_collisions() -> None:
    # Real Cyrillic <-> English nickname & honorific variants
    for q in ("МрДилер", "Мр Дилер", "Мистер Дилер", "Мистер Диллер", "МрДилера", "Дилер"):
        assert name_match_score(q, "MR Dealer", "Mystadealer") >= 0.88, f"Failed for {q}"
    assert name_match_score("Дипсик", "DeepSeek", "deepseek_ai") >= 0.88
    assert name_match_score("Квен", "Qwen", "qwen_bot") >= 0.88
    assert name_match_score("Феникс", "Phoenix", "phoenix_dev") >= 0.80
    assert name_match_score("Авеле", "Avele", "avelesun") >= 0.90
    assert phonetic_lat("MR Dealer") == phonetic_lat("МрДилер") == "mrdiler"
    assert phonetic_lat("Qwen") == phonetic_lat("Квен") == "kven"

    # Strict anti-collision invariants
    for q, dn, un in (
        ("Вика", "Виктор", "viktor_99"),
        ("Ника", "Никита", "nikita_1"),
        ("Дима", "Диана", "diana_k"),
        ("Олег", "Ольга", "olga_v"),
    ):
        assert name_match_score(q, dn, un) < 0.72, f"Collision on {q} vs {dn}"
    assert phonetic_match_score("Марина", "Мария", "maria_m") == 0.0


def test_people_directory_resolves_old_sender_and_parenthetical_aliases(tmp_path: Path) -> None:
    async def _run() -> None:
        db = Database(tmp_path / "slavik.db")
        await db.connect()
        try:
            eng = MemoryEngine(db)
            await eng.ensure_schema()
            cid = -1002567687026
            # Insert MR Dealer far earlier than last 300 messages!
            await db.save_message(
                chat_id=cid, msg_id=100, sender_id=8683954357,
                sender_name="MR Dealer", sender_username="Mystadealer",
                reply_to_msg_id=None, text="Большой рейтинг 76 игр 3 сезона через Fable", is_bot=False,
            )
            for i in range(320):
                await db.save_message(
                    chat_id=cid, msg_id=200 + i, sender_id=5000 + (i % 5),
                    sender_name=f"Chatter{i % 5}", sender_username=f"ch{i % 5}",
                    reply_to_msg_id=None, text="обычный трёп", is_bot=False,
                )
            # Also seed an alias & parenthetical nickname in memory
            await eng.upsert_memory_item(
                chat_id=cid, family="atomic", kind="fact", subject_user_id=8683954357,
                statement="MR Dealer (Нефтяной Магнат) анализирует нейромафию",
                source_msg_id=100,
            )
            cnt = await sync_people_directory_from_db(db, cid, force=True)
            assert cnt >= 6

            res = await resolve_chat_person(db, None, cid, "МрДилер")
            assert res["match"] is not None
            uid, dn, un, sc = res["match"]
            assert uid == 8683954357 and dn == "MR Dealer" and un == "Mystadealer" and sc >= 0.88

            # Parenthetical alias extracted automatically!
            res_nick = await resolve_chat_person(db, None, cid, "Нефтяной Магнат")
            assert res_nick["match"] is not None and res_nick["match"][0] == 8683954357

            # forget_user scrubs chat_people_directory cleanly
            await eng.forget_user(chat_id=cid, user_id=8683954357, all_chats=False)
            cur = await db.conn.execute(
                "SELECT COUNT(*) FROM chat_people_directory WHERE chat_id=? AND user_id=?",
                (cid, 8683954357),
            )
            assert int((await cur.fetchone())[0]) == 0
        finally:
            await db.close()

    asyncio.run(_run())


def test_search2_unresolved_sender_min_chars_timeline_and_reply_parents(tmp_path: Path) -> None:
    async def _run() -> None:
        db = Database(tmp_path / "slavik.db")
        await db.connect()
        try:
            eng = MemoryEngine(db)
            await eng.ensure_schema()
            cid = -1002567687026
            await upsert_person(db, cid, 8683954357, "MR Dealer", "Mystadealer")

            # Fake Telethon messages across multiple dates with short + long posts & a reply parent
            class _FakeSender:
                def __init__(self, uid: int, fn: str, un: str = ""):
                    self.id = uid
                    self.first_name = fn
                    self.last_name = ""
                    self.username = un

            class _FakeMsg:
                def __init__(self, mid: int, dt: datetime, snd: _FakeSender, txt: str, rto: int = 0, photo: bool = False):
                    self.id = mid
                    self.date = dt
                    self.sender_id = snd.id
                    self.sender = snd
                    self.raw_text = txt
                    self.reply_to_msg_id = rto or None
                    self.reply_to = SimpleNamespace(reply_to_msg_id=rto, forum_topic=False, reply_to_top_id=None) if rto else None
                    self.media = SimpleNamespace() if photo else None
                    self.photo = self.media if photo else None
                    self.document = None
                    self.voice = None
                    self.video = None
                    self.action = None

                async def get_sender(self):
                    return self.sender

            dealer = _FakeSender(8683954357, "MR Dealer", "Mystadealer")
            aig = _FakeSender(999111, "Айганым", "aiganym_K")
            long_post_1 = "Рейтинг моделей 3 сезона по 76 играм через Claude Fable: " + ("детальный разбор ходов шерифа и мафии " * 10)
            long_post_2 = "Перепроверка оценок пятью моделями Opus, Fable, Grok, Zai, ChatGPT: " + ("таблица баллов и графики " * 12)
            fake_msgs = [
                _FakeMsg(490774, datetime(2026, 8, 7, 14, 0, tzinfo=timezone.utc), dealer, long_post_1, photo=True),
                _FakeMsg(490775, datetime(2026, 8, 7, 14, 5, tzinfo=timezone.utc), dealer, "ок"),
                _FakeMsg(541010, datetime(2026, 9, 1, 15, 0, tzinfo=timezone.utc), dealer, long_post_2, rto=490774, photo=True),
                _FakeMsg(535709, datetime(2026, 8, 20, 12, 0, tzinfo=timezone.utc), aig, "Офигенная инфографика!", rto=490774),
            ]
            by_id = {m.id: m for m in fake_msgs}

            class _FakeClient:
                async def iter_messages(self, chat_id, **kw):
                    fu = kw.get("from_user")
                    for m in fake_msgs:
                        if fu and m.sender_id != fu:
                            continue
                        yield m

                async def get_messages(self, chat_id, ids=None, **kw):
                    if isinstance(ids, list):
                        return [by_id.get(i) for i in ids]
                    return by_id.get(ids)

                async def get_participants(self, chat_id, **kw):
                    return []

            ctx = _make_ctx(db, eng, cid, msg_id=767686, client=_FakeClient())
            ex = ToolExecutor(ctx)

            # 1. Search by Cyrillic 'МрДилер' + min_chars=200 + timeline=True -> finds both longposts, drops "ок"!
            from slavik_bot.tool_domains.chat_history_dispatch import dispatch_chat_history_tool
            out = await dispatch_chat_history_tool(
                ex, "chat_search",
                {"sender": "МрДилер", "min_chars": 200, "timeline": True},
            )
            assert "MR Dealer" in out and "@Mystadealer" in out
            assert "#490774" in out and "#541010" in out
            assert "#490775" not in out  # short "ок" filtered out!
            assert "КАРТА АКТИВНОСТИ ПО ДАТАМ" in out
            assert "F-" in out  # persisted into Search Working Memory!

            # 2. Unresolved sender -> explicit diagnostic (NEVER silent empty result!)
            out_miss = await dispatch_chat_history_tool(
                ex, "chat_search",
                {"sender": "СовершенноНесуществующийЮзер999"},
            )
            assert "⚠️ Автор «СовершенноНесуществующийЮзер999» не найден" in out_miss

            # 3. Standalone reply_parent hydration discovers parent author & snippet
            hits_sample = [{"msg_id": 535709, "sender_id": 999111, "sender": "Айганым", "reply_to_id": 490774, "text": "Офигенная инфографика!"}]
            hyd = await hydrate_reply_parents(_FakeClient(), db, cid, hits_sample)
            assert hyd == 1
            assert hits_sample[0]["reply_to_sender"] == "MR Dealer"
            assert "Рейтинг моделей" in hits_sample[0]["reply_to_snippet"]
        finally:
            await db.close()

    asyncio.run(_run())


def test_search_notebook_sliding_window_and_memory_open_promote(tmp_path: Path) -> None:
    async def _run() -> None:
        db = Database(tmp_path / "slavik.db")
        await db.connect()
        try:
            eng = MemoryEngine(db)
            await eng.ensure_schema()
            cid = -1002567687026

            fid = await record_search_finding(
                db, chat_id=cid, tool_name="chat_search",
                query_summary="sender=MR Dealer 07.08..02.09",
                compact_digest="10 постов с разборами 3 сезона (#490774, #541010)",
                full_payload="Полный дамп найденных ссылок #490774 и #541010",
                msg_ids=[490774, 541010],
                people=["MR Dealer (@Mystadealer)"],
            )
            assert fid > 0

            rec = await list_recent_findings(db, cid)
            assert len(rec) == 1
            blk = format_search_notebook_block(rec)
            assert f"F-{fid}" in blk and "MR Dealer" in blk

            # Open via memory_open(ref="F-<id>") without touching Telegram
            ctx = _make_ctx(db, eng, cid, msg_id=767700, client=None)
            ex = ToolExecutor(ctx)
            opened = await handle_memory_tool(ex, "memory_open", {"ref": f"F-{fid}"}, wrap_untrusted=lambda l, b: b)
            j_open = json.loads(opened)
            assert j_open["ok"] is True and j_open["ref"] == f"F-{fid}"
            assert "#490774" in j_open["full_text"]

            # Promote finding via remember(..., source_msg_id=490774)
            rem = await handle_memory_tool(
                ex, "remember",
                {"statement": "MR Dealer делал разборы 3 сезона через Fable", "family": "culture", "source_msg_id": 490774},
                wrap_untrusted=lambda l, b: b,
            )
            assert json.loads(rem)["ok"] is True
            rec2 = await list_recent_findings(db, cid)
            assert int(rec2[0]["promoted"]) == 1
            assert "[в памяти]" in format_search_notebook_block(rec2)

            # Also visible for nightly Dream
            dr_finds = await list_findings_for_dream(db, cid, since_ts=time.time() - 3600)
            assert len(dr_finds) == 1 and int(dr_finds[0]["id"]) == fid
        finally:
            await db.close()

    asyncio.run(_run())


def test_controlled_self_evolution_and_dream_discoveries(tmp_path: Path) -> None:
    async def _run() -> None:
        db = Database(tmp_path / "slavik.db")
        await db.connect()
        try:
            eng = MemoryEngine(db)
            await eng.ensure_schema()
            cid = -1002567687026
            ctx = _make_ctx(db, eng, cid, msg_id=767710, client=None)
            ex = ToolExecutor(ctx)

            # Create evolution entry via remember(family='self_evolution')
            r1 = json.loads(await handle_memory_tool(
                ex, "remember",
                {
                    "family": "self_evolution",
                    "kind": "community_note",
                    "title": "Аналитика Нейромафии",
                    "statement": "В чате Тостера есть серьёзная традиция аналитики игр (MR Dealer, Nds)",
                    "source_msg_id": 490774,
                },
                wrap_untrusted=lambda l, b: b,
            ))
            assert r1["ok"] is True and r1["op"] == "created" and r1["ref"].startswith("E-")
            ref_e = r1["ref"]

            # Evolve same topic -> version=2 + prev_statement kept!
            r2 = json.loads(await handle_memory_tool(
                ex, "remember",
                {
                    "family": "self_evolution",
                    "kind": "view",
                    "title": "Аналитика Нейромафии",
                    "statement": "Аналитика игр MR Dealer вдохновила Nds на всю систему качественных оценок",
                    "source_msg_id": 767707,
                },
                wrap_untrusted=lambda l, b: b,
            ))
            assert r2["ok"] is True and r2["op"] == "evolved" and r2["version"] == 2
            assert "традиция аналитики" in r2["prev_statement"]

            # Open and archive rollback via memory_open / memory_change
            op_e = json.loads(await handle_memory_tool(ex, "memory_open", {"ref": ref_e}, wrap_untrusted=lambda l, b: b))
            assert op_e["ok"] is True and op_e["version_num"] == 2
            entries = await list_evolution_entries(db, cid)
            blk_e = format_self_evolution_block(entries)
            assert ref_e in blk_e and "раньше:" in blk_e

            ch_e = json.loads(await handle_memory_tool(ex, "memory_change", {"ref": ref_e, "op": "archive"}, wrap_untrusted=lambda l, b: b))
            assert ch_e["ok"] is True and ch_e["op"] == "archived"
            assert await list_evolution_entries(db, cid, status="active") == []

            # Auto-cooling cap test
            for idx in range(10):
                await upsert_evolution_entry(
                    db, scope_chat_id=cid, topic=f"Тема {idx}", statement=f"Вывод номер {idx}",
                    salience=5 + (idx % 3), max_active_per_scope=5,
                )
            active_e = await list_evolution_entries(db, cid, status="active", limit=20)
            assert len(active_e) == 5

            # Dream verification of discoveries & self_evolution grounded in findings
            now_t = time.time()
            msg_rows = {10: {"msg_id": 10, "sender_id": 1, "is_bot": 1, "ts": now_t, "text": "ого, крутой разбор"}}
            findings_map = {
                7: {"id": 7, "query_summary": "MR Dealer", "compact_digest": "разборы", "msg_ids_json": "[490774, 541010]"},
            }
            ver, vstats = verify_dream_output(
                {
                    "discoveries": [
                        {"topic": "MR Dealer", "statement": "Делал разбор 76 игр", "finding_id": 7, "src_msg_id": 490774},
                        {"topic": "Фейк", "statement": "Выдуманная находка", "finding_id": 999, "src_msg_id": 1},
                    ],
                    "self_evolution": [
                        {"category": "community_note", "topic": "История чата", "statement": "Теперь знаю историю рейтингов", "finding_id": 7, "src": []},
                        {"category": "view", "topic": "Без опоры", "statement": "Ни на что не ссылается", "finding_id": 0, "src": [999999]},
                    ],
                },
                msg_rows_by_id=msg_rows,
                active_items_by_id={},
                findings_by_id=findings_map,
            )
            assert len(ver["discoveries"]) == 1 and ver["discoveries"][0]["finding_id"] == 7
            assert len(ver["self_evolution"]) == 1 and ver["self_evolution"][0]["finding_id"] == 7
            assert vstats["kept"] == 2 and vstats["dropped"] == 2
        finally:
            await db.close()

    asyncio.run(_run())


def test_style_coach_has_no_regex_judges_of_speech() -> None:
    # Constitution Art. 2: the scale of a turn and stale wording are judged by AI, not by regex classifiers
    import slavik_bot.style_coach as sc_mod
    for gone in ("detect_dynamic_level", "detect_speech_cliche_repetition", "format_motif_telemetry_line"):
        assert not hasattr(sc_mod, gone), gone
    sc_ctx = build_style_coach_context(recent_bot_replies=["Ну, по факту не проблема, а особенность?", "Проверил логи"])
    assert "НЕДАВНИЕ РЕПЛИКИ СЛАВИКА" in sc_ctx and "по факту не проблема" in sc_ctx


def test_v1230_hard_budgets_and_kv_cache_invariance() -> None:
    # 1. TOOL_SCHEMAS exact count & byte ceiling
    assert len(TOOL_SCHEMAS) == 55
    raw_tools = json.dumps(TOOL_SCHEMAS, ensure_ascii=False)
    assert len(raw_tools) < 31100, f"TOOL_SCHEMAS grew too big: {len(raw_tools)}"

    # 2. static_sys <= 18,500 even with NSFW + 12 max stickers + custom_note
    p_slavik = next(p for p in DEFAULT_PERSONAS if p["id"] == "slavik")
    max_stickers = [
        {"doc_id": 100000 + i, "alt_emoji": "🔥", "pack_short": f"pack_{i}", "pack_title": f"Пак {i}" * 3}
        for i in range(12)
    ]
    s_sfw = build_static_system_prompt(p_slavik, {"allow_stickers": 1, "allow_nsfw": 0}, max_stickers)
    s_nsfw = build_static_system_prompt(
        p_slavik, {"allow_stickers": 1, "allow_nsfw": 1, "custom_note": "Чат для обсуждения ИИ и мемов" * 3}, max_stickers
    )
    assert len(s_sfw) <= 18500, f"SFW static_sys={len(s_sfw)}"
    assert len(s_nsfw) <= 18500, f"NSFW static_sys={len(s_nsfw)}"

    # 3. Search notebook & self_evolution live strictly in dyn_ctx (never pollute static_sys!)
    dyn = build_dynamic_context_block(
        chat={"chat_id": -1001, "title": "Test"},
        owner_id=1, owner_username="owner",
        sender_id=2, sender_name="User", sender_username="u",
        summary_row={}, matched_lore=[],
        search_notebook_block="• [F-1 19:00 | chat_search: MR Dealer] 10 постов",
        self_evolution_block="• [E-1 view] Тема: новый взгляд",
    )
    assert "РАБОЧАЯ ТЕТРАДЬ ПОИСКА" in dyn and "F-1" in dyn
    assert "МОЙ ЖИВОЙ ОПЫТ И СДВИГИ" in dyn and "E-1" in dyn
    assert "F-1" not in s_sfw and "E-1" not in s_sfw


@pytest.mark.asyncio
async def test_paused_growth_preserves_relevant_self_memory_only(tmp_path):
    from slavik_bot.memory_engine.evolution import search_self_entries

    db = Database(tmp_path / "peak.db")
    await db.connect()
    try:
        await MemoryEngine(db).ensure_schema()
        for scope, stmt in ((0, "гитара общая"), (-1, "гитара местная"), (-2, "гитара чужая"), (-1, "пианино")):
            entry = await upsert_evolution_entry(db, scope_chat_id=scope, topic=stmt, statement=stmt)
            assert entry["ok"]
        await db.set_setting("self_growth_enabled", "0")
        blocked = await upsert_evolution_entry(db, scope_chat_id=-1, topic="гитара", statement="гитара новая")
        assert blocked["error"] == "self_growth_paused"
        rows = await search_self_entries(db, -1, "гитара", limit=6)
        assert {row["content"] for row in rows} == {"гитара общая", "гитара местная"}
        assert await search_self_entries(db, -1, "") == []
    finally:
        await db.close()
