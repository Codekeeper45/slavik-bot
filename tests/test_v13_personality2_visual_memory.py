"""Comprehensive v13 test suite: Personality 2.0, Afterthought, Unified family='self',
Voluntary Visual & Sticker Personal Memory, Stage 0 Hotfixes, and the Flooded Theater Vertical Slice.
"""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.llm import LLMClient
from slavik_bot.memory import MemoryManager
from slavik_bot.memory_engine.afterthought import run_chat_afterthought, verify_afterthought_output
from slavik_bot.memory_engine.associations import AssociationEngine
from slavik_bot.memory_engine.engine import MemoryEngine
from slavik_bot.memory_engine.evolution import (
    change_evolution_entry,
    format_self_evolution_block,
    list_evolution_entries,
    migrate_self_evolution_to_memory_items,
    open_evolution_entry,
    upsert_evolution_entry,
)
from slavik_bot.memory_engine.relationships import add_relationship_event, get_relationship_brief, get_relationship_events
from slavik_bot.memory_engine.visual_memory import (
    get_media_links_for_items,
    link_memory_media,
    list_favorite_sticker_doc_ids,
    list_personal_visual_memories,
    lookup_sent_media,
    parse_media_ref,
    record_sent_media,
    refs_require_local_scope,
)
from slavik_bot.persona import DEFAULT_PERSONAS, build_static_system_prompt, format_relationship_vector
from slavik_bot.prompt_assembler import assemble_chat_messages
from slavik_bot.search_notebook import mark_finding_promoted, record_search_finding
from slavik_bot.sticker_gif_engine import search_stickers_hybrid
from slavik_bot.style_coach import (
    DEFAULT_STYLE_COACH_MODE,
    EDITOR_STYLE_COACH_PROMPT,
    generate_style_coach_hint,
)
from slavik_bot.tool_domains.memory_agency import handle_memory_tool
from slavik_bot.tool_domains.schemas import TOOL_SCHEMAS
from slavik_bot.tool_domains.web_dispatch import _strip_web_boilerplate
from slavik_bot.tools import ToolContext, ToolExecutor


def _make_ctx(
    db: Database,
    eng: MemoryEngine,
    chat_id: int,
    *,
    sender_id: int = 101,
    sender_name: str = "Юзер",
    msg_id: int = 500,
    is_owner: bool = False,
    is_dm: bool = False,
) -> ToolContext:
    settings = Settings(
        owner_id=1000000001,
        db_path=db.path,
    )
    eff_sender = settings.owner_id if is_owner else sender_id
    return ToolContext(
        client=None,
        db=db,
        llm=None,
        memory=None,
        quotas=None,
        sender=None,
        art=None,
        fish=None,
        sandbox=None,
        settings=settings,
        chat={"chat_id": chat_id, "title": "TestChat", "allow_stickers": 1, "allow_tg_links": 1},
        chat_id=chat_id,
        msg_id=msg_id,
        sender_id=eff_sender,
        sender_name=sender_name,
        is_dm=is_dm,
        memory_engine=eng,
    )


# ---------------------------------------------------------------------------
# 1. Stage 0 Hotfixes: Decision-1 timeout/429 fallback, quota provenance,
#    web boilerplate strip, exact finding IDs, memory_agency safety, voice edge
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_v13_decision1_429_fallback_and_wall_budget() -> None:
    import slavik_bot.llm as llm_mod

    settings = Settings(opencode_go_api_key="test-key")
    llm = LLMClient(settings)
    llm_mod._OPENCODE_429_UNTIL = 0.0
    llm._opencode_429_until = 0.0
    calls: list[str] = []

    class _FakeResp:
        def __init__(self, status_code: int, payload: dict[str, Any]) -> None:
            self.status_code = status_code
            self._payload = payload
            self.text = json.dumps(payload)

        def json(self) -> dict[str, Any]:
            return self._payload

    class _FakeHTTPFallback:
        async def post(self, url: str, headers: Any = None, json: Any = None, timeout: Any = None) -> _FakeResp:
            mdl = str((json or {}).get("model") or "")
            calls.append(mdl)
            if len(calls) == 1:
                return _FakeResp(429, {"error": {"message": "rate_limit_exceeded"}})
            return _FakeResp(
                200,
                {
                    "answers": {
                        "addressed": {"type": "score", "value": 0.85},
                        "should_reply": {"type": "noul", "value": True},
                    }
                },
            )

    llm._http = _FakeHTTPFallback()  # type: ignore[assignment]
    out = await llm.decision_evaluate(
        state={"trigger": "Славик, глянь"},
        questions={
            "addressed": {"type": "score", "question": "addressed?"},
            "should_reply": {"type": "noul", "question": "reply?"},
        },
        model="gemini-decision-1",
        timeout=4.0,
    )
    assert out["answers"]["addressed"]["value"] == 0.85
    assert calls == ["gemini-decision-1", "gpt-6-luna-decision"]
    # Cooldown MUST NOT trigger when fallback candidate succeeded!
    assert llm_mod._OPENCODE_429_UNTIL == 0.0

    # Hanging candidate must be aborted by total wall-clock budget cleanly (never 63s hang!)
    class _FakeHTTPHang:
        async def post(self, *a: Any, **kw: Any) -> Any:
            await asyncio.sleep(5.0)
            return _FakeResp(200, {"answers": {}})

    llm._http = _FakeHTTPHang()  # type: ignore[assignment]
    t0 = time.monotonic()
    with pytest.raises((TimeoutError, RuntimeError)):
        await llm.decision_evaluate(
            state={"trigger": "привет"},
            questions={"should_reply": {"type": "noul", "question": "reply?"}},
            model="gemini-decision-1",
            timeout=2.5,
        )
    elapsed = time.monotonic() - t0
    assert elapsed < 4.5


def test_v13_stage0_quota_provenance_window_span_web_strip_and_voice_edge() -> None:
    # 1. Quota notice rendered honestly as system message, NOT Slavik's own speech (#3443)
    now = time.time()
    assembled = assemble_chat_messages(
        static_sys="SYS",
        dyn_ctx="DYN",
        recent_msgs=[
            {"msg_id": 100, "sender_id": 50, "sender_name": "Игрок", "text": "нарисуй кота", "is_bot": 0, "ts": now - 120},
            {
                "msg_id": 101,
                "sender_id": 7000000001,
                "sender_name": "Славик",
                "text": "⏱ Лимит генерации артов на сегодня исчерпан",
                "media_type": "system_quota_notice",
                "is_bot": 1,
                "ts": now - 60,
            },
        ],
        sender_name="Игрок",
        msg_id=102,
        trigger_text="а завтра получится?",
        window_meta={"window_count": 2, "first_msg_id": 100, "last_msg_id": 101, "earlier_count": 50},
    )
    joined = "\n".join(str(m.get("content") or "") for m in assembled.messages)
    assert "системное уведомление о лимите (отправлено автоматически кодом, НЕ твоя реплика)" in joined
    # Exact visible UTC+5 period header (#3405-#3407)
    assert "период " in joined and "UTC+5" in joined

    # 2. Boilerplate strip before web_extract finding digest (F-6)
    raw_web = "Skip to main content\nThis browser is no longer supported. Upgrade to Microsoft Edge.\nAccept all cookies\nReal article body: Python 3.14 adds free-threaded improvements."
    cleaned = _strip_web_boilerplate(raw_web)
    assert "Microsoft Edge" not in cleaned
    assert "Skip to main content" not in cleaned
    assert "Python 3.14 adds free-threaded improvements" in cleaned

    # 3. Bold/sharp banter preserved in persona & StyleCoach editor mode; mechanical tone commands gone
    p_slavik = next(p for p in DEFAULT_PERSONAS if p["id"] == "slavik")
    assert "руби остро и прямо" in p_slavik["system_prompt"]
    assert "вступиться за своего" in p_slavik["system_prompt"]
    assert DEFAULT_STYLE_COACH_MODE == "full"
    assert "дерзость" in EDITOR_STYLE_COACH_PROMPT.lower()
    assert "не пиши за него готовые фразы" in EDITOR_STYLE_COACH_PROMPT.lower()
    rel_vec = format_relationship_vector(respect=2, trust=1, friction=8)
    assert "трение 8/10" in rel_vec
    assert "отвечаешь холодно" not in rel_vec


@pytest.mark.asyncio
async def test_v13_stage0_exact_finding_id_and_remember_safety(tmp_path: Path) -> None:
    db = Database(tmp_path / "stage0.db")
    await db.connect()
    try:
        eng = MemoryEngine(db)
        await eng.ensure_schema()
        cid = -1001234
        await db.upsert_chat(cid, "Stage0Chat", "", "supergroup")

        # Exact integer match in mark_finding_promoted (123 MUST NOT match 41234!)
        f1 = await record_search_finding(
            db, chat_id=cid, tool_name="chat_search", query_summary="q1", compact_digest="d1", msg_ids=[41234], full_payload="full1"
        )
        f2 = await record_search_finding(
            db, chat_id=cid, tool_name="chat_search", query_summary="q2", compact_digest="d2", msg_ids=[123], full_payload="full2"
        )
        await mark_finding_promoted(db, cid, msg_id=123)
        cur = await db.conn.execute("SELECT id, promoted FROM search_findings WHERE id IN (?, ?) ORDER BY id", (f1, f2))
        rows = {int(r["id"]): int(r["promoted"]) for r in await cur.fetchall()}
        assert rows[f1] == 0  # 41234 untouched!
        assert rows[f2] == 1  # 123 promoted!

        # target_user_not_found NEVER silently overwrites c.sender_id!
        ctx = _make_ctx(db, eng, cid, sender_id=1000000001, sender_name="Owner", is_owner=True)
        ex = ToolExecutor(ctx)
        r_bad = json.loads(
            await handle_memory_tool(
                ex,
                "remember",
                {"statement": "любит чай", "family": "atomic", "target_user": "ПризрачныйЧеловек999"},
                wrap_untrusted=lambda l, b: b,
            )
        )
        assert r_bad["ok"] is False
        assert r_bad["error"] == "target_user_not_found"

        # pet_peeve & curiosity route into unified memory_items(family='self')!
        r_pp = json.loads(
            await handle_memory_tool(
                ex,
                "remember",
                {"statement": "бесит когда обрезают контекст на полуслове", "family": "self_evolution", "kind": "pet_peeve", "title": "Обрезка контекста"},
                wrap_untrusted=lambda l, b: b,
            )
        )
        assert r_pp["ok"] is True and r_pp["ref"].startswith("E-")
        eid = int(r_pp["id"])
        cur_m = await db.conn.execute("SELECT family, kind, status FROM memory_items WHERE id = ?", (eid,))
        mrow = await cur_m.fetchone()
        assert mrow is not None and mrow["family"] == "self" and mrow["kind"] == "pet_peeve" and mrow["status"] == "active"

        # Compressor hall='self' routes to status='shadow' candidate (NEVER canon!) + open_loop sets real subject_user_id!
        for idx_m in range(1, 62):
            if idx_m == 10:
                await db.save_message(cid, idx_m, 7000000001, "Славик", "slavik_userbot", None, "Внезапно стал фанатом классики", is_bot=True)
            elif idx_m == 11:
                await db.save_message(cid, idx_m, 777, "Дима", "dima777", None, "сделай потом постер к выходным")
            else:
                await db.save_message(cid, idx_m, 777, "Дима", "dima777", None, f"реплика обсуждения {idx_m}")

        class _FakeCompLLM:
            async def chat_complete(self, *a: Any, **kw: Any) -> dict[str, Any]:
                return {
                    "content": json.dumps({
                        "summary": "Обсуждали музыку и постер к выходным",
                        "palace": [
                            {"hall": "self", "topic": "Музыка", "quote": "Внезапно стал фанатом классики", "keywords": "классика", "salience": 6, "src": [10]},
                            {"hall": "open_loops", "topic": "Постер", "quote": "доделать постер к выходным", "keywords": "постер выходные", "salience": 7, "src": [11]},
                        ],
                    }, ensure_ascii=False),
                    "prompt_tokens": 100,
                    "completion_tokens": 80,
                    "latency_ms": 15,
                }

        mm = MemoryManager(db, llm=_FakeCompLLM(), memory_engine=eng)
        compressed = await mm._compress_history(cid)
        assert compressed is True
        cur_sh = await db.conn.execute(
            "SELECT family, kind, status FROM memory_items WHERE scope_chat_id = ? AND kind = 'self_candidate'",
            (cid,),
        )
        sh = await cur_sh.fetchone()
        assert sh is not None and sh["status"] == "shadow"

        cur_ol = await db.conn.execute(
            "SELECT subject_user_id, share_scope FROM memory_items WHERE scope_chat_id = ? AND kind = 'open_loop'",
            (cid,),
        )
        ol = await cur_ol.fetchone()
        assert ol is not None and int(ol["subject_user_id"]) == 777 and ol["share_scope"] == "local"
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# 2. Unified `memory_items(family='self')` migration & versioning
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_v13_unified_self_evolution_migration_and_stable_ids(tmp_path: Path) -> None:
    db = Database(tmp_path / "evo_v13.db")
    await db.connect()
    try:
        eng = MemoryEngine(db)
        await eng.ensure_schema()
        cid = -100555
        await db.upsert_chat(cid, "EvoChat", "", "supergroup")

        # Seed legacy self_evolution rows including corrupted ID #8
        now = time.time()
        await db.conn.execute(
            """INSERT INTO self_evolution(id, scope_chat_id, category, topic, statement, prev_statement, evidence_ref, origin, version_num, salience, status, created_at, updated_at)
               VALUES (7, ?, 'taste', 'Острый юмор', 'Хорошая подколка всегда точнее дежурной вежливости', 'Раньше держал дистанцию', '#100', 'self', 2, 8, 'active', ?, ?),
                      (8, ?, 'view', 'Сломанный артефакт', 'Битая строка E-8', '', '', 'dream', 1, 5, 'active', ?, ?)""",
            (cid, now, now, cid, now, now),
        )
        await db.conn.commit()

        mig = await migrate_self_evolution_to_memory_items(db, skip_ids=[8])
        assert mig["migrated"] == 1
        assert mig["skipped"] == 1
        # Idempotent 2nd run
        mig2 = await migrate_self_evolution_to_memory_items(db, skip_ids=[8])
        assert mig2["migrated"] == 0

        entries = await list_evolution_entries(db, cid, include_global=False)
        assert len(entries) == 1
        e0 = entries[0]
        assert e0["topic"] == "Острый юмор"
        assert e0["prev_statement"] == "Раньше держал дистанцию"
        assert e0["version_num"] == 2

        # Evolve -> keeps stable head ID (`E-id == M-id`) + creates real superseded history row!
        evolved = await upsert_evolution_entry(
            db,
            scope_chat_id=cid,
            topic="Острый юмор",
            statement="Острая подколка хороша по делу, но в техническом выводе не должна мешать фактам",
            category="taste",
            evidence_ref="#250",
        )
        assert evolved["ok"] is True and evolved["op"] == "evolved"
        assert evolved["id"] == e0["id"]
        assert evolved["version"] == 3

        # Open via memory_open('M-<id>', view='versions') -> full series history in memory_items!
        m_open = await eng.memory_open(chat_id=cid, ref=f"M-{e0['id']}", view="versions")
        assert m_open["ok"] is True
        assert m_open["family"] == "self"
        assert len(m_open["versions"]) >= 3

        # Open via E-<id> and supersede via change_evolution_entry
        e_open = await open_evolution_entry(db, cid, f"E-{e0['id']}")
        assert e_open["ok"] is True and e_open["version_num"] == 3
        ch = await change_evolution_entry(db, chat_id=cid, ref=f"E-{e0['id']}", op="archive", is_owner=True)
        assert ch["ok"] is True and ch["op"] == "archived"
        assert await list_evolution_entries(db, cid, include_global=False, status="active") == []
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# 3. Voluntary Visual & Sticker Personal Memory:
#    remember(refs), recall(lane='visual'), favorite boost, retention-pin,
#    durable sent_media_log, cross-chat privacy isolation, forget_me cascade
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_v13_voluntary_visual_sticker_memory_privacy_pin_and_forget_me(tmp_path: Path) -> None:
    db = Database(tmp_path / "vis_v13.db")
    await db.connect()
    try:
        eng = MemoryEngine(db)
        await eng.ensure_schema()
        cid_a = -1001111
        cid_b = -1002222
        await db.upsert_chat(cid_a, "ChatA", "", "supergroup")
        await db.upsert_chat(cid_b, "ChatB", "", "supergroup")

        # 1. Ref parser + privacy scope enforcement
        pr_st = parse_media_ref("sticker:555001")
        assert pr_st == {"media_source": "sticker", "media_key": "doc:555001", "role_in_memory": "favorite"}
        assert refs_require_local_scope([pr_st]) is False
        pr_msg = parse_media_ref("msg:30265", default_chat_id=cid_a)
        assert pr_msg == {"media_source": "chat_msg", "media_key": f"msg:{cid_a}:30265", "role_in_memory": "subject"}
        assert refs_require_local_scope([pr_msg]) is True

        # 2. Seed two stickers; Slavik voluntarily marks #555001 as his personal favorite in ChatA ONLY!
        await db.upsert_sticker(
            doc_id=555001, access_hash=11, file_reference_b64="", pack_short="cats", pack_title="Cats",
            alt_emoji="😼", description="ухмыляющийся кот в очках", mood_tags="кот ухмылка сарказм", approved=1, chat_scope=0,
        )
        await db.upsert_sticker(
            doc_id=555002, access_hash=12, file_reference_b64="", pack_short="cats", pack_title="Cats",
            alt_emoji="😼", description="обычный кот в очках", mood_tags="кот ухмылка сарказм", approved=1, chat_scope=0,
        )
        ctx_a = _make_ctx(db, eng, cid_a, sender_id=1000000001, sender_name="Owner", is_owner=True, msg_id=800)
        ex_a = ToolExecutor(ctx_a)
        r_fav = json.loads(
            await handle_memory_tool(
                ex_a,
                "remember",
                {
                    "statement": "Этот ухмыляющийся кот идеально заходит когда подкалываю ChatA",
                    "family": "self_evolution",
                    "kind": "taste",
                    "title": "Любимый кот ChatA",
                    "refs": ["sticker:555001@favorite"],
                },
                wrap_untrusted=lambda l, b: b,
            )
        )
        assert r_fav["ok"] is True
        assert r_fav.get("media_links") and r_fav["media_links"][0]["media_key"] == "doc:555001"

        # Favorite doc_ids visible in ChatA, NOT leaked into ChatB!
        favs_a = await list_favorite_sticker_doc_ids(eng, cid_a)
        favs_b = await list_favorite_sticker_doc_ids(eng, cid_b)
        assert 555001 in favs_a
        assert 555001 not in favs_b

        # Sticker hybrid search ranks personal favorite #555001 #1 in ChatA!
        ranked_st, _ = await search_stickers_hybrid(
            db, None, query="кот в очках", chat_id=cid_a, limit=4, favorite_doc_ids=favs_a, use_vector=False
        )
        assert ranked_st and int(ranked_st[0]["doc_id"]) == 555001

        # 3. Attempting scope='global' with a chat-private vault photo is FORCED to chat-local!
        f_pinned = tmp_path / "pinned.jpg"
        f_unpinned = tmp_path / "unpinned.jpg"
        f_pinned.write_bytes(b"\xff\xd8\xff\xe0pinned")
        f_unpinned.write_bytes(b"\xff\xd8\xff\xe0unpinned")
        vid_pinned = await db.save_media_item(
            chat_id=cid_a, source_msg_id=901, media_kind="photo",
            title="Важный реф театра", tags="театр", note="", vision_desc="затопленный зал",
            file_path=str(f_pinned), mime_type="image/jpeg", added_by=201,
            source_kind="auto_photo",
        )
        vid_old = await db.save_media_item(
            chat_id=cid_a, source_msg_id=902, media_kind="photo",
            title="Случайное фото", tags="", note="", vision_desc="стена",
            file_path=str(f_unpinned), mime_type="image/jpeg", added_by=202,
            source_kind="auto_photo",
        )
        r_vmem = json.loads(
            await handle_memory_tool(
                ex_a,
                "remember",
                {
                    "statement": "Культовый кадр затопленного театра",
                    "family": "culture",
                    "scope": "global",  # must be forced to local because of vault ref!
                    "refs": [f"vault:{vid_pinned}"],
                },
                wrap_untrusted=lambda l, b: b,
            )
        )
        assert r_vmem["ok"] is True
        cur_vm = await db.conn.execute("SELECT scope_chat_id, share_scope FROM memory_items WHERE id = ?", (int(r_vmem["id"]),))
        vrow = await cur_vm.fetchone()
        assert int(vrow["scope_chat_id"]) == cid_a and vrow["share_scope"] == "local"

        # 4. Retention-pin: rotate_chat_auto_gallery(max_auto=10) deletes older unpinned auto_photo, NEVER deletes linked vid_pinned!
        for k_idx in range(11):
            f_extra = tmp_path / f"extra_{k_idx}.jpg"
            f_extra.write_bytes(f"extra-{k_idx}".encode())
            await db.save_media_item(
                chat_id=cid_a, source_msg_id=903 + k_idx, media_kind="photo",
                title=f"Новое фото {k_idx}", tags="", note="", vision_desc="стол",
                file_path=str(f_extra), mime_type="image/jpeg", added_by=202,
                source_kind="auto_photo",
            )
        rotated = await db.rotate_chat_auto_gallery(cid_a, max_auto=10)
        assert rotated >= 1
        assert await db.get_media_item(vid_pinned) is not None  # PROTECTED by memory_media_links!
        assert f_pinned.is_file()
        assert await db.get_media_item(vid_old) is None  # Unpinned rotated out!

        # 5. recall(lane='visual') & memory_open expose media_links cleanly (isolated from ChatB)
        rec_a = json.loads(
            await handle_memory_tool(ex_a, "recall", {"lane": "visual", "query": "театра"}, wrap_untrusted=lambda l, b: b)
        )
        assert rec_a["ok"] is True and rec_a["count"] >= 1
        assert any(any(ml["key"] == f"vault:{vid_pinned}" for ml in it["media_links"]) for it in rec_a["items"])

        ctx_b = _make_ctx(db, eng, cid_b, sender_id=301, sender_name="Чужой")
        ex_b = ToolExecutor(ctx_b)
        rec_b = json.loads(
            await handle_memory_tool(ex_b, "recall", {"lane": "visual", "query": "театра"}, wrap_untrusted=lambda l, b: b)
        )
        assert rec_b["count"] == 0

        m_op = await eng.memory_open(chat_id=cid_a, ref=f"M-{r_vmem['id']}", view="summary")
        assert m_op["ok"] is True and m_op.get("media_links")

        # 6. Durable sent_media_log survives restart (pure SQLite lookup)
        await record_sent_media(eng, chat_id=cid_a, msg_id=950, media_source="sticker", media_key="doc:555001", turn_id="t950")
        found_sm = await lookup_sent_media(eng, cid_a, 950)
        assert found_sm is not None and found_sm["media_key"] == "doc:555001"

        # 7. forget_me cascade (Q10): erases user 201's vault + memory_media_links + scrubs attribution in multi-person art while keeping art row!
        await db.save_message(cid_a, 901, 201, "Дима", "dima201", None, "держи мой реф")
        await db.save_art_generation(
            chat_id=cid_a, msg_id=960, job_id="j960", kind="photo", model="img", edit_mode=False,
            raw_request="групповой арт", scene_prompt="scene", ref_notes="реф от Дима и Алексей",
            refs=[], participants=["Дима", "Алексей"], qa_verdict="OK",
        )
        await eng.nudge_portrait(chat_id=cid_a, user_id=201, display_name="Дима", username="dima201")
        await eng.forget_user(chat_id=cid_a, user_id=201, all_chats=False)

        # Link to erased vault item is gone!
        links_after = await get_media_links_for_items(eng, [int(r_vmem["id"])])
        assert not links_after.get(int(r_vmem["id"]))
        # Multi-participant art row STILL EXISTS, but Дима scrubbed and Алексей preserved!
        ag_after = await db.get_art_generation(cid_a, 960)
        assert ag_after is not None
        assert "Дима" not in (ag_after.get("participants") or [])
        assert "Алексей" in (ag_after.get("participants") or [])
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# 4. Flooded Theater Vertical Slice (ChatA #30265 -> #30341 -> Afterthought
#    -> Pair-First Recall after Window Clear -> Newcomer Isolation!)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_v13_flooded_theater_vertical_slice_end_to_end(tmp_path: Path) -> None:
    db = Database(tmp_path / "theater.db")
    await db.connect()
    try:
        eng = MemoryEngine(db)
        await eng.ensure_schema()
        cid = -1001000001516
        uid_dima = 41001
        uid_alex = 41002
        uid_new = 41999
        await db.upsert_chat(cid, "Сборище", "sharysteam18", "supergroup")
        await db.update_chat(cid, enabled=1, afterthought_enabled=1)

        # Seed the real-life ChatA scene:
        # #30265 Dima sends flooded theater ref -> #30340 Dima asks for poster ->
        # #30341 Slavik delivers art -> #30342 Alex praises ("получилось отлично") ->
        # #30343 Dima rates "8.05" + reaction 👌 on #30341
        await db.save_message(cid, 30265, uid_dima, "Дмитрий", "dima", None, "Вот мой реф затопленного театра и Фурины", media_type="photo", media_desc="затопленный зал театра")
        await db.save_message(cid, 30340, uid_dima, "Дмитрий", "dima", 30265, "Сделай из этого ещё и кино-постер с титрами")
        await db.save_message(cid, 30341, 7000000001, "Славик", "slavik_userbot", 30340, "", media_type="photo", media_desc="Арт затопленного театра", is_bot=True)
        await db.save_message(cid, 30342, uid_alex, "Алексей", "alex", 30341, "Ого, получилось отлично, вода прям живая!")
        await db.save_message(cid, 30343, uid_dima, "Дмитрий", "dima", 30341, "Даю 8.05 из 10, свет огонь, но постер ты так и не дорисовал")
        await db.save_art_generation(
            chat_id=cid, msg_id=30341, job_id="job_theater", kind="photo", model="gpt-image",
            edit_mode=False, raw_request="затопленный театр с Фуриной", scene_prompt="flooded theater",
            refs=[{"kind": "chat_msg", "msg_id": 30265, "label": "Дмитрий"}],
            participants=["Дмитрий"], qa_verdict="OK",
        )
        await record_sent_media(eng, chat_id=cid, msg_id=30341, media_source="art_gen", media_key=f"art:{cid}:30341")

        # Observable outcomes recorded into chat_feedback
        await db.log_chat_feedback(
            chat_id=cid, turn_id="t_30341", trigger_kind="reply", bot_msg_id=30341,
            actor_user_id=uid_alex, actor_name="Алексей", feedback_kind="reply_to_bot",
            sentiment=1, followup_msg_id=30342, preview="Ого, получилось отлично, вода прям живая!",
        )
        await db.log_chat_feedback(
            chat_id=cid, turn_id="t_30341", trigger_kind="reply", bot_msg_id=30341,
            actor_user_id=uid_dima, actor_name="Дмитрий", feedback_kind="reply_to_bot",
            sentiment=1, followup_msg_id=30343, preview="Даю 8.05 из 10, но постер не дорисовал",
        )
        await db.log_chat_feedback(
            chat_id=cid, turn_id="t_30341", trigger_kind="reply", bot_msg_id=30341,
            actor_user_id=uid_dima, actor_name="Дмитрий", feedback_kind="reaction",
            sentiment=1, emoji="👌", preview="",
        )

        # Run «Послевкусие» (batched afterthought) with deterministic LLM response
        class _FakeAfterthoughtLLM:
            async def chat_complete(self, messages: Any, **kw: Any) -> dict[str, Any]:
                return {
                    "content": json.dumps({
                        "episodes": [
                            {
                                "user_id": uid_dima,
                                "kind": "art",
                                "summary": "Делал арт затопленного театра по рефу Дмитрия — оценил на 8.05 и 👌",
                                "slavik_action": "Сгенерировал арт затопленного театра art:30341 по рефу #30265",
                                "human_reaction": "Поставил 8.05/10 и 👌, но напомнил про недоделанный постер",
                                "unresolved_note": "Кино-постер с титрами по затопленному театру (#30340)",
                                "msg_id": 30341,
                                "reaction_msg_id": 30343,
                                "evidence_kind": "observation",
                                "salience": 8,
                                "refs": ["msg:30265", "art:30341"],
                            },
                            {
                                "user_id": uid_alex,
                                "kind": "praise",
                                "summary": "Алексей похвалил воду на арте затопленного театра",
                                "slavik_action": "Показал арт art:30341",
                                "human_reaction": "Сказал «получилось отлично, вода прям живая»",
                                "unresolved_note": "",
                                "msg_id": 30341,
                                "reaction_msg_id": 30342,
                                "evidence_kind": "observation",
                                "salience": 6,
                                "refs": ["art:30341"],
                            },
                            # Hallucinated fake user & msg MUST be dropped by verifier!
                            {
                                "user_id": 999999,
                                "kind": "moment",
                                "summary": "Выдуманный эпизод",
                                "msg_id": 888888,
                            },
                        ],
                        "impressions": [
                            {"user_id": uid_dima, "dynamic_note": "Придирчивый, но честный оценщик артов — ставит дробные оценки вроде 8.05", "msg_id": 30343},
                        ],
                        "open_loops": [
                            {"user_id": uid_dima, "statement": "Доделать кино-постер с титрами по затопленному театру", "msg_id": 30340, "salience": 8},
                        ],
                        "visual_memories": [
                            {"user_id": uid_dima, "statement": "Затопленный театр Дмитрия (реф #30265 -> арт #30341 на 8.05)", "refs": ["msg:30265", "art:30341"], "cues": ["театр", "фурина", "8.05"], "salience": 8},
                        ],
                        "lessons": [],
                    }, ensure_ascii=False),
                    "prompt_tokens": 300,
                    "completion_tokens": 220,
                }

        res_af = await run_chat_afterthought(db, eng, _FakeAfterthoughtLLM(), cid)
        assert res_af["ok"] is True
        assert res_af["applied"]["episodes"] == 2
        assert res_af["applied"]["impressions"] == 1
        assert res_af["applied"]["open_loops"] == 1
        assert res_af["applied"]["visual_memories"] == 1
        assert res_af["verify"]["dropped"] == 1

        # Second run immediately skips (cursor advanced -> idempotent!)
        res_af2 = await run_chat_afterthought(db, eng, _FakeAfterthoughtLLM(), cid)
        assert res_af2.get("skipped") == "no_new_outcomes"

        # Now simulate 100 messages later (dialogue window cleared):
        # 1) Dmitry speaks -> pair-first recall surfaces his 8.05 episode, unfulfilled poster, AND visual ref!
        s1_dima = await eng.recall_system1(chat_id=cid, query="ну как там дела с артом?", sender_id=uid_dima)
        blk_dima = s1_dima.rendered_dynamic_block
        assert "8.05" in blk_dima
        assert "постер" in blk_dima.lower()
        assert "art:" in blk_dima or "msg:" in blk_dima

        # 2) Alex speaks -> sees HIS praise episode, NOT Dmitry's unfulfilled poster!
        s1_alex = await eng.recall_system1(chat_id=cid, query="привет, как сам?", sender_id=uid_alex)
        blk_alex = s1_alex.rendered_dynamic_block
        assert "получилось отлично" in blk_alex
        assert "8.05" not in blk_alex

        # 3) Newcomer speaks -> ZERO cross-person bleed of Dmitry's private 8.05 / poster card!
        s1_new = await eng.recall_system1(chat_id=cid, query="привет всем!", sender_id=uid_new)
        blk_new = s1_new.rendered_dynamic_block
        assert "8.05" not in blk_new
        assert "Кино-постер" not in blk_new

        # 4) AssociationEngine scans speaker's pair episodes FIRST!
        assoc = AssociationEngine()
        ares = await assoc.surface_associations(
            db, eng, cid, trigger_text="снова про затопленный театр вспомнил", sender_id=uid_dima, max_items=4
        )
        assert "8.05" in ares.block_text or "театр" in ares.block_text.lower()
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# 5. Hard Budgets & StyleCoach Editor Mode Contract
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_v13_hard_budgets_and_style_coach_editor_contract() -> None:
    assert len(TOOL_SCHEMAS) == 54
    raw_s = json.dumps(TOOL_SCHEMAS, ensure_ascii=False)
    assert len(raw_s) < 31100, f"TOOL_SCHEMAS={len(raw_s)} >= 31100"

    p_slavik = next(p for p in DEFAULT_PERSONAS if p["id"] == "slavik")
    s_nsfw = build_static_system_prompt(p_slavik, {"allow_stickers": 1, "allow_nsfw": 1}, [])
    assert len(s_nsfw) <= 18500, f"static_sys={len(s_nsfw)} > 18500"

    captured: dict[str, Any] = {}

    class _CapLLM:
        async def chat_complete(self, **kw: Any) -> dict[str, Any]:
            captured.update(kw)
            return {
                "content": "Дерзко осадни без повтора шутки про менделеева — уже четвёртый ход про неё. Дай короткий резкий укол по сути.",
                "model": kw.get("model"),
            }

    out = await generate_style_coach_hint(
        _CapLLM(),
        chat_id=-1001,
        chat_title="Test",
        sender_name="Макс",
        trigger_text="да ты опять таблицу химиков тащишь",
        recent_msgs=[],
        mode="editor",
    )
    assert out["ok"] is True
    assert out["mode"] == "editor"
    assert captured["max_tokens"] == 240
    assert len(out["hint"]) <= 280


@pytest.mark.asyncio
async def test_v13_ensure_schema_upgrades_legacy_relationship_events(tmp_path: Path) -> None:
    """Regression guard: existing Kubik DBs with pre-v13 relationship_events (no status/author columns) MUST upgrade cleanly."""
    db = Database(tmp_path / "legacy_upgrade.db")
    await db.connect()
    try:
        async with db._write_lock:
            await db.conn.execute(
                """CREATE TABLE relationship_events (
                       id INTEGER PRIMARY KEY AUTOINCREMENT,
                       chat_id INTEGER NOT NULL,
                       user_id INTEGER NOT NULL,
                       kind TEXT NOT NULL DEFAULT 'moment',
                       summary TEXT NOT NULL,
                       msg_id INTEGER NOT NULL DEFAULT 0,
                       salience INTEGER NOT NULL DEFAULT 5,
                       created_at REAL NOT NULL
                   )"""
            )
            await db.conn.execute(
                "INSERT INTO relationship_events(chat_id, user_id, kind, summary, msg_id, salience, created_at) VALUES (-1001, 42, 'moment', 'old', 1, 5, 100.0)"
            )
            await db.conn.commit()
        eng = MemoryEngine(db)
        await eng.ensure_schema()
        cur = await db.conn.execute("SELECT author, status FROM relationship_events WHERE user_id = 42")
        row = await cur.fetchone()
        assert row is not None and row["author"] == "legacy" and row["status"] == "accepted"
    finally:
        await db.close()
