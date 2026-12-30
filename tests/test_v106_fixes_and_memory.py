"""Comprehensive real-DB regression tests for v10.6 P0 fixes, Humanity/Style upgrades,
Memory Phases 2-5 (Relationships + Hysteresis, Nightly Dream, Unconscious Associations,
Feedback Loop & Memory Initiative), and Web Panel `dream_enabled` toggle."""
from __future__ import annotations

import json
import sqlite3
import time
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.living_engine import LivingEngine
from slavik_bot.memory import MemoryManager
from slavik_bot.memory_engine import (
    AssociationEngine,
    AuthorityTier,
    MemoryEngine,
    compute_relationship_stage,
    run_chat_dream,
    verify_dream_output,
)
from slavik_bot.persona import (
    DEFAULT_PERSONAS,
    SELF_LORE,
    SLAVIK_SELF_CORE,
    build_dynamic_context_block,
    build_static_system_prompt,
)
from slavik_bot.style_coach import (
    DEFAULT_STYLE_COACH_MODEL,
    DEFAULT_STYLE_COACH_PROMPT,
    build_style_coach_context,
    generate_style_coach_hint,
)
from slavik_bot.tg_client import SlavikUserbot
from slavik_bot.tool_domains.batch_helpers import (
    format_art_generation_meta,
    format_art_refs_caption,
    make_avatar_cast_sheet,
)
from slavik_bot.tool_domains.toster_archive import (
    TosterArchive,
    _parse_t,
    chat_allowed,
)
from slavik_bot.tools import TOOL_SCHEMAS, ToolContext, ToolExecutor
from slavik_bot.web_panel import create_app


TZ_LOCAL = timezone(timedelta(hours=5))


async def _make_db(tmp_path: Path, name: str = "v106.db") -> Database:
    db = Database(tmp_path / name)
    await db.connect()
    return db


# ---------------------------------------------------------------------------
# 1. P0 Fixes: toster_archive reader, art helpers, lore search, privacy gate,
#    repeat_request_note, bootstrap_defaults, NSFW budget, StyleCoach timeout
# ---------------------------------------------------------------------------


def test_toster_archive_speaker_matching_parse_t_and_oldest_order(tmp_path: Path) -> None:
    # Speaker matching: aliases & exact word boundaries, NEVER Гемма == Гемини or Тостер == ТостерГПТ
    assert TosterArchive._speaker_match("Гемма", "Гемма") is True
    assert TosterArchive._speaker_match("Гемма", "Гемини") is False
    assert TosterArchive._speaker_match("Гемини", "Гемма") is False
    assert TosterArchive._speaker_match("Тостер", "ТостерГПТ") is False
    assert TosterArchive._speaker_match("Клод", "Claude") is True
    assert TosterArchive._speaker_match("Зая", "Зэя") is True

    # Float timestamp parsing
    assert _parse_t("12.5") == pytest.approx(12.5)
    assert _parse_t("1:02.5") == pytest.approx(62.5)
    assert _parse_t("1:02:03.25") == pytest.approx(3723.25)

    # Create a real miniature archive SQLite DB matching toster_archive schema
    arch_db = tmp_path / "archive.db"
    conn = sqlite3.connect(str(arch_db))
    conn.executescript(
        """
        CREATE TABLE videos (
            video_id TEXT PRIMARY KEY,
            title TEXT,
            upload_date TEXT,
            duration_sec INTEGER,
            stage TEXT,
            fmt TEXT,
            roster_json TEXT,
            n_utterances INTEGER
        );
        CREATE TABLE utterances (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            video_id TEXT,
            start REAL,
            end REAL,
            speaker TEXT,
            text TEXT,
            source TEXT
        );
        CREATE TABLE passages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            video_id TEXT,
            start REAL,
            end REAL,
            speakers TEXT,
            text TEXT,
            embedding BLOB
        );
        CREATE VIRTUAL TABLE utterances_fts USING fts5(text, speaker, utt_id UNINDEXED);
        """
    )
    conn.execute("INSERT INTO videos VALUES('v_done_1111', 'Мафия #1', '20260101', 3600, 'done', 'mafia', '[\"Клод\"]', 55)")
    conn.execute("INSERT INTO videos VALUES('v_wip__2222', 'Мафия WIP', '20260102', 3600, 'vision', 'mafia', '[\"Клод\"]', 1)")
    for i in range(1, 56):
        st, en = float(i * 10), float(i * 10 + 5)
        conn.execute(
            "INSERT INTO utterances(video_id, start, end, speaker, text, source) VALUES(?, ?, ?, ?, ?, ?)",
            ("v_done_1111", st, en, "Клод", f"реплика номер {i} мафия", "vision"),
        )
        conn.execute(
            "INSERT INTO passages(video_id, start, end, speakers, text, embedding) VALUES(?, ?, ?, ?, ?, NULL)",
            ("v_done_1111", st, en, "Клод", f"Клод: реплика номер {i} мафия"),
        )
    conn.execute(
        "INSERT INTO utterances(video_id, start, end, speaker, text, source) VALUES(?, ?, ?, ?, ?, ?)",
        ("v_wip__2222", 5.0, 10.0, "Клод", "реплика номер 0 мафия", "vision"),
    )
    conn.execute(
        "INSERT INTO passages(video_id, start, end, speakers, text, embedding) VALUES(?, ?, ?, ?, ?, NULL)",
        ("v_wip__2222", 5.0, 10.0, "Клод", "Клод: реплика номер 0 мафия"),
    )
    conn.execute("INSERT INTO utterances_fts(text, speaker, utt_id) SELECT text, speaker, id FROM utterances")
    conn.commit()
    conn.close()

    rdr = TosterArchive(str(arch_db))
    oldest = rdr.search("мафия", None, speaker="Claude", order="oldest", limit=3)
    assert len(oldest["results"]) == 3
    assert [h["at"] for h in oldest["results"]] == ["0:10", "0:20", "0:30"]
    assert all(h["video"] == "Мафия #1" for h in oldest["results"])

    newest = rdr.search("мафия", None, speaker="Клод", order="newest", limit=2)
    assert [h["at"] for h in newest["results"]] == ["9:10", "9:00"]

    bad = rdr.read(video="no_such_vid")
    assert "error" in bad

    s_obj = Settings(owner_id=1529155574)
    s_obj.toster_archive_chats = "-1002567687026"
    assert chat_allowed(s_obj, 1529155574) is False   # Embro 07.12: only the two fandom chats, not the owner DM
    assert chat_allowed(s_obj, -1002567687026) is True
    assert chat_allowed(s_obj, 99999) is False


def test_art_batch_helpers_caps_and_corrupt_avatar_safety(tmp_path: Path) -> None:
    from PIL import Image

    # >6 avatars caption should NOT truncate at 6 (supports up to 12)
    refs_10 = [f"аватар Участник{i} (@u{i})" for i in range(1, 11)]
    ref_entries_10 = [{"kind": "avatar", "name": f"Участник{i}", "username": f"u{i}"} for i in range(1, 11)]
    cap = format_art_refs_caption(ref_entries_10, chat_id=-1001)
    assert "Участник10" in cap and "Участник1" in cap

    meta = format_art_generation_meta({"msg_id": 1, "raw_request": "все 10", "refs": ref_entries_10})
    assert "Участник10" in meta

    # Cast sheet skips corrupt image bytes cleanly and fits long labels without raising
    good_p = tmp_path / "good.png"
    Image.new("RGB", (64, 64), (40, 120, 200)).save(good_p)
    bad_p = tmp_path / "corrupt.png"
    bad_p.write_bytes(b"not_a_real_image")
    sheet_bytes, sheet_mime = make_avatar_cast_sheet([
        ("ОченьДлинноеИмяКотороеРаньшеВылезалоЗаКрайТайла1234567890", good_p.read_bytes(), "image/png"),
        ("БитыйАватар", bad_p.read_bytes(), "image/png"),
    ])
    assert sheet_mime == "image/jpeg" and len(sheet_bytes) > 100


@pytest.mark.asyncio
async def test_search_lore_scoring_stems_word_boundaries_and_cooldown(tmp_path: Path) -> None:
    db = await _make_db(tmp_path, "lore.db")
    try:
        for it in SELF_LORE:
            await db.upsert_lore(it["slug"], it["title"], it["aliases"], it["content"], "", "global")
        # 1. 3-char stem: еда -> еду
        h_food = await db.search_lore("какую еду ты любишь?", limit=2, chat_id=-1001, kind="self")
        assert any(r["slug"] == "self_food" for r in h_food)

        # 2. Trailing-digit stem: RDR2 / рдр2
        h_rdr = await db.search_lore("а что думаешь про рдр2?", limit=2, chat_id=-1001, kind="self")
        assert any(r["slug"] == "self_games" for r in h_rdr)

        # 3. Inflected multi-word phrase: пицца с ананасами <-> пиццу с ананасами
        h_pizza = await db.search_lore("ты реально за пиццу с ананасами?", limit=2, chat_id=-1001, kind="self")
        assert h_pizza and h_pizza[0]["slug"] == "self_food"

        # 4. Word-boundary guard: "раньше ты" MUST NOT match "раньше тыкву"
        h_pumpkin = await db.search_lore("я раньше тыкву не любил", limit=2, chat_id=-1001, kind="self")
        assert all(r["slug"] != "self_reinhard" for r in h_pumpkin)

        # 5. Cooldown rotates self_* out
        h_cd = await db.search_lore("ты реально за пиццу с ананасами?", limit=2, chat_id=-1001, kind="self", cooldown_slugs={"self_food"})
        assert all(r["slug"] != "self_food" for r in h_cd)
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_self_note_privacy_gate_and_memory_change_crud(tmp_path: Path) -> None:
    db = await _make_db(tmp_path, "self_priv.db")
    try:
        await db.set_setting("self_memory_since", "1000")
        await db.upsert_chat(-100500, title="NSFWGroup", chat_type="supergroup")
        await db.update_chat(-100500, allow_nsfw=1)
        await db.upsert_chat(-100600, title="NoirGroup", chat_type="supergroup")
        await db.update_chat(-100600, persona_id="noir_detective")

        mm = MemoryManager(db, llm=None)
        fold = {10: {"msg_id": 10, "sender_id": 1, "is_bot": 1, "ts": 2000.0, "text": "мне нравится джаз"}}
        it = {"hall": "self", "topic": "Джаз", "quote": "Ему нравится ночной джаз", "keywords": "джаз музыка", "src": [10]}

        # DM -> scoped to chat_1529155574 (NEVER leaks to group -1001!)
        dm_slug = await mm._save_self_note(1529155574, it, fold)
        assert dm_slug.startswith("self_note_")
        assert not await db.search_lore("ночной джаз", limit=3, chat_id=-1001, kind="self")
        assert any(r["slug"] == dm_slug for r in await db.search_lore("ночной джаз", limit=3, chat_id=1529155574, kind="self"))

        # NSFW group -> scoped to chat_-100500 (NEVER leaks to SFW group -1001!)
        nsfw_slug = await mm._save_self_note(-100500, dict(it, topic="Пошлый мем"), fold)
        assert not await db.search_lore("пошлый мем", limit=3, chat_id=-1001, kind="self")
        assert any(r["slug"] == nsfw_slug for r in await db.search_lore("пошлый мем", limit=3, chat_id=-100500, kind="self"))

        # Alternate persona -> scoped to chat_-100600
        noir_slug = await mm._save_self_note(-100600, dict(it, topic="Нуар кофе"), fold)
        assert not await db.search_lore("нуар кофе", limit=3, chat_id=-1001, kind="self")

        # Constitution Art. 9: memory_change can edit and delete self_note_* entries!
        me = MemoryEngine(db)
        await me.ensure_schema()
        settings = Settings(db_path=tmp_path / "self_priv.db", owner_id=1529155574)
        ctx = ToolContext(
            client=None, db=db, llm=None, memory=mm, quotas=None, sender=None, art=None,
            fish=None, sandbox=None, settings=settings, chat={"chat_id": 1529155574},
            chat_id=1529155574, msg_id=20, sender_id=1529155574, sender_name="Embro",
            is_dm=True, memory_engine=me,
        )
        ex = ToolExecutor(ctx)
        upd_raw = await ex.execute("memory_change", {"ref": dm_slug, "op": "edit", "statement": "Теперь любит синтвейв"})
        upd = json.loads(upd_raw)
        assert upd["ok"] is True and "Раньше думал" in upd["content"]

        del_raw = await ex.execute("memory_change", {"ref": dm_slug, "op": "delete"})
        assert json.loads(del_raw)["ok"] is True
        assert all(r["slug"] != dm_slug for r in await db.list_lore())
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_repeat_request_note_isolates_reply_topic_media_and_bootstrap_preserves_edits(tmp_path: Path) -> None:
    settings = Settings(db_path=tmp_path / "boot.db", owner_id=1529155574)
    db = Database(settings.db_path)
    await db.connect()
    try:
        bot = object.__new__(SlavikUserbot)
        bot.db, bot.settings = db, settings
        bot.quotas = type("Q", (), {"load_tier_specs": AsyncMock()})()
        bot._recent_trigger_texts = OrderedDict()
        bot._recent_bot_turns = OrderedDict()

        ask = "перерисуй эту картинку"
        # Same text replying to DIFFERENT msg_id -> NOT a duplicate!
        assert await bot._repeat_request_note(-1001, 42, 100, ask, reply_to_id=50) == ""
        assert await bot._repeat_request_note(-1001, 42, 101, ask, reply_to_id=51) == ""
        # Same text in DIFFERENT forum topic -> NOT a duplicate!
        assert await bot._repeat_request_note(-1001, 42, 102, ask, reply_to_id=50, thread_id=9) == ""
        # Same text with DIFFERENT media_sig -> NOT a duplicate!
        assert await bot._repeat_request_note(-1001, 42, 103, ask, reply_to_id=50, media_sig="фото:кот") == ""
        # Exact same (chat, user, thread, reply, media) -> triggers factual note!
        note = await bot._repeat_request_note(-1001, 42, 104, ask, reply_to_id=50)
        assert "#104" in note and "#100" in note

        # bootstrap_defaults syncs SELF_LORE, then preserves Embro's manual Web Panel edit on restart!
        await bot.bootstrap_defaults()
        await db.upsert_lore("self_games", "Игры (правка Embro)", "игры, rdr2", "Ручная правка из панели", "", "global")
        await db.set_setting("self_lore_hash", "stale_hash_forcing_resync")
        await bot.bootstrap_defaults()
        games_row = next(r for r in await db.list_lore() if r["slug"] == "self_games")
        assert games_row["content"] == "Ручная правка из панели"
    finally:
        await db.close()


def test_nsfw_static_prompt_budget_and_avatar_canon() -> None:
    p = next(x for x in DEFAULT_PERSONAS if x["id"] == "slavik")
    st = [{"doc_id": i + 1, "alt_emoji": "😎", "pack_short": "p", "description": "x" * 90} for i in range(12)]
    sys_sfw = build_static_system_prompt(p, {"allow_stickers": 1}, st)
    sys_nsfw = build_static_system_prompt(p, {"allow_stickers": 1, "allow_nsfw": 1}, st)
    assert len(sys_sfw) <= 18500
    assert len(sys_nsfw) <= 18500
    assert "аниме-девочка" in SLAVIK_SELF_CORE
    assert "—" not in SLAVIK_SELF_CORE
    assert len(SLAVIK_SELF_CORE) < 1400
    assert len(json.dumps(TOOL_SCHEMAS, ensure_ascii=False)) < 31100

    # Dynamic context supports include_self_core=False (when SLAVIK_SELF_CORE sits in stable_world_block)
    dyn_no_core = build_dynamic_context_block(
        chat={"chat_id": -1001, "title": "T"}, owner_id=1, owner_username="o",
        sender_id=2, sender_name="Вася", sender_username="", summary_row={}, matched_lore=[],
        include_self_core=False, associations_block="• (эпизод) Спорили про RDR2 (#44)",
    )
    assert not dyn_no_core.startswith(SLAVIK_SELF_CORE)
    assert "### ВСПЛЫЛО В ГОЛОВЕ" in dyn_no_core and "RDR2 (#44)" in dyn_no_core


@pytest.mark.asyncio
async def test_style_coach_passes_transport_timeout_and_enriched_context() -> None:
    assert DEFAULT_STYLE_COACH_MODEL == "custom/deepseek-v4.1-flash-1017"
    assert "6 человеческих регистров" in DEFAULT_STYLE_COACH_PROMPT

    ctx = build_style_coach_context(
        self_core=SLAVIK_SELF_CORE,
        self_lore=[{"title": "Игры", "content": "Любит честную механику"}],
        daily_vibe="вечерняя ирония",
        relationship_brief="• Стадия: близкий свой человек\n• Общая история: спор про Factorio (#12)",
        golden_replies=[{"text": "Ну ты и загнул, конечно", "likes": 5}],
    )
    assert "ЯДРО ХАРАКТЕРА СЛАВИКА" in ctx
    assert "ОТНОШЕНИЯ С СОБЕСЕДНИКОМ" in ctx
    assert "ЧТО ЗАШЛО В ЭТОМ ЧАТЕ" in ctx and "Ну ты и загнул" in ctx

    captured_kw: dict[str, Any] = {}

    class _FakeLLM:
        async def chat_complete(self, messages, **kw):
            captured_kw.update(kw)
            return {"content": "Регистр: свойский трёп. Ответь сухо и живо.", "model": DEFAULT_STYLE_COACH_MODEL}

    res = await generate_style_coach_hint(
        _FakeLLM(),
        chat_id=-1001,
        chat_title="Чат",
        sender_name="Вася",
        trigger_text="Как тебе игра?",
        recent_msgs=[],
        extra_context=ctx,
        timeout=7.5,
    )
    assert res["ok"] is True
    assert captured_kw.get("timeout") == pytest.approx(7.5)
    assert captured_kw.get("model") == DEFAULT_STYLE_COACH_MODEL


# ---------------------------------------------------------------------------
# 2. Phase 2: Relationship Timeline + Hysteresis Stages + forget_me Scrub
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_phase2_relationship_timeline_hysteresis_and_forget_me(tmp_path: Path) -> None:
    # Hysteresis: dropping friction slightly doesn't immediately flip 'tense', and single jab doesn't drop 'close'
    assert compute_relationship_stage(0, 0, 0, 0)[0] == "stranger"
    assert compute_relationship_stage(4, 5, 1, 5)[0] == "close"
    assert compute_relationship_stage(2, 3, 3, 5, prev_stage="close")[0] == "close"  # hysteresis holds!
    assert compute_relationship_stage(1, 0, 6, 2)[0] == "tense"
    assert compute_relationship_stage(1, 0, 4, 2, prev_stage="tense")[0] == "tense"  # hysteresis holds!
    assert compute_relationship_stage(3, 0, 4, 2)[0] == "rival"

    db = await _make_db(tmp_path, "rel.db")
    me = MemoryEngine(db)
    try:
        await me.ensure_schema()
        await me.upsert_portrait(
            chat_id=-1001, user_id=77, display_name="Кирилл", username="kirill",
            portrait="Любит спорить про игры и кино", respect=4, trust=5, friction=1,
            authority_tier=int(AuthorityTier.PEER_ASSERTION),
        )
        r1 = await me.add_relationship_event(
            chat_id=-1001, user_id=77, kind="debate",
            summary="Спорили про концовку Disco Elysium", msg_id=501, salience=7,
        )
        assert r1["ok"] is True and not r1.get("deduped")
        # Duplicate same msg_id is deduplicated cleanly
        r2 = await me.add_relationship_event(
            chat_id=-1001, user_id=77, kind="debate",
            summary="Спорили про концовку Disco Elysium", msg_id=501, salience=7,
        )
        assert r2.get("deduped") is True

        brief = await me.get_relationship_brief(-1001, 77)
        assert "близкий свой человек" in brief
        assert "Disco Elysium" in brief and "#501" in brief

        s1 = await me.recall_system1(chat_id=-1001, query="Кирилл, привет", sender_id=77, focused_user_ids=[77])
        assert "Общая история:" in s1.rendered_dynamic_block and "Disco Elysium" in s1.rendered_dynamic_block

        # forget_me MUST scrub relationship_events (Constitution Art. 9)
        await me.forget_user(chat_id=-1001, user_id=77, all_chats=False)
        assert await me.get_relationship_events(-1001, 77) == []
        # Adding an event older than cutoff_ts is blocked by erasure fence
        old_ev = await me.add_relationship_event(
            chat_id=-1001, user_id=77, kind="moment", summary="Старый эпизод", msg_id=10, created_at=time.time() - 3600,
        )
        assert old_ev.get("skipped") == "erased_fence"
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# 3. Phase 3: Nightly Dream ("Сон") — Gated by dream_enabled, Verified Writes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_phase3_nightly_dream_gate_verification_and_writes(tmp_path: Path) -> None:
    db = await _make_db(tmp_path, "dream.db")
    me = MemoryEngine(db)
    try:
        await me.ensure_schema()
        await db.set_setting("self_memory_since", "1000")
        await db.upsert_chat(-1002, title="DreamChat", chat_type="supergroup")
        await db.update_chat(-1002, enabled=1, dream_enabled=0)

        # Gated OFF when dream_enabled=0
        skipped = await run_chat_dream(db, me, llm=None, chat_id=-1002)
        assert skipped["ok"] is True and skipped["skipped"] == "dream_disabled"

        # Enable dream_enabled=1 and seed real messages + open_loop + duplicate memory items
        await db.update_chat(-1002, dream_enabled=1)
        now = time.time()
        msgs = [
            (101, 50, "Вася", 0, "Я сегодня пробую Factorio наконец-то"),
            (102, 50, "Вася", 0, "Блин, конвейеры меня уже затянули до ночи"),
            (103, 999, "Славик", 1, "Factorio честно наказывает за халтуру, но конвейеры это кайф"),
            (104, 50, "Вася", 0, "Все, я закрыл задачу с графиком, всё работает!"),
            (105, 51, "Петя", 0, "Ого, реально получилось"),
            (106, 50, "Вася", 0, "Да, больше не висит"),
            (107, 999, "Славик", 1, "Как по мне, старые стратегии честнее современных гач"),
            (108, 51, "Петя", 0, "Согласен полностью"),
        ]
        for mid, uid, nm, is_b, txt in msgs:
            await db.save_message(
                chat_id=-1002, msg_id=mid, sender_id=uid, sender_name=nm,
                sender_username="", reply_to_msg_id=None, text=txt, is_bot=bool(is_b),
            )
        loop_res = await me.upsert_memory_item(
            chat_id=-1002, family="atomic", kind="open_loop", subject_user_id=50,
            statement="Вася делает задачу с графиком", salience=6, share_scope="local",
            authored_at=now - 24 * 3600,
        )
        dup_keep = await me.upsert_memory_item(
            chat_id=-1002, family="atomic", kind="fact", subject_user_id=50,
            statement="Вася любит конвейеры", salience=6,
        )
        dup_drop = await me.upsert_memory_item(
            chat_id=-1002, family="atomic", kind="fact", subject_user_id=50,
            statement="Вася обожает строить конвейерные линии", salience=4,
        )
        cool_it = await me.upsert_memory_item(
            chat_id=-1002, family="atomic", kind="fact", subject_user_id=51,
            statement="Петя чинил старый роутер", salience=3,
        )

        # Fake LLM returns a mix of VALID citations and HALLUCINATED/INVALID citations!
        dream_payload = {
            "questions": [{"q": "Что нового?", "a": "Вася сел в Factorio", "src": [101, 999999]}],
            "insights": [
                {"user_id": 50, "kind": "pattern", "text": "Вася быстро втягивается в сложные механики", "src": [101, 102, 888888]},
                {"user_id": 50, "kind": "pattern", "text": "Галлюцинация с 1 источником", "src": [101]},
            ],
            "portrait_diffs": [
                {"user_id": 50, "kind": "moment", "changed": "Затянулся в Factorio и закрыл график", "why": "довел дело", "src": [102, 104]},
                {"user_id": 51, "kind": "moment", "changed": "Чужое сообщение", "why": "не Петя", "src": [101]},
            ],
            "cleanup": {
                "resolved_loops": [
                    {"item_id": loop_res["id"], "how": "закрыл задачу", "src": [104]},
                    {"item_id": dup_keep["id"], "how": "не open_loop", "src": [104]},
                ],
                "duplicates": [
                    {"keep": dup_keep["id"], "drop": [dup_drop["id"], dup_keep["id"]], "why": "дубль"},
                ],
                "cool_down": [{"item_id": cool_it["id"], "why": "устарело"}],
            },
            "self_notes": [
                {"topic": "Старые стратегии", "quote": "Старые стратегии честнее современных гач", "keywords": "стратегии гачи", "src": [107]},
                {"topic": "Чужая реплика", "quote": "Попытка выдать чужое за Славика", "keywords": "фейк", "src": [101]},
            ],
            "self_day": {"did": "обсуждал Factorio", "worked": "живой спор", "didnt": "", "think_of_chat": "бодрый чат", "src": [103]},
        }

        class _DreamLLM:
            async def chat_complete(self, messages, **kw):
                return {"content": json.dumps(dream_payload, ensure_ascii=False), "usage": {"input_tokens": 500, "output_tokens": 200}}

        res = await run_chat_dream(db, me, _DreamLLM(), -1002)
        assert res["ok"] is True
        assert res["applied"]["insights"] == 1
        assert res["applied"]["relationship_events"] == 1
        assert res["applied"]["resolved_loops"] == 1
        assert res["applied"]["dedup_archived"] == 1
        assert res["applied"]["cooled_down"] == 1
        assert res["applied"]["self_notes"] == 1
        assert res["applied"]["self_day_saved"] == 1

        # Verify persisted DB state!
        assert await db.get_setting("dream_done_-1002", "") == datetime.now(TZ_LOCAL).strftime("%Y-%m-%d")
        assert "Factorio" in await db.get_setting("last_dream_self_day", "")
        logs = await me.list_dream_logs(-1002)
        assert len(logs) == 1 and logs[0]["input_tokens"] == 500
        # Duplicate drop & resolved open_loop are archived; cool_it is cooling
        cur = await me.conn.execute("SELECT id, status FROM memory_items WHERE id IN (?, ?, ?)", (loop_res["id"], dup_drop["id"], cool_it["id"]))
        statuses = {int(r["id"]): r["status"] for r in await cur.fetchall()}
        assert statuses[loop_res["id"]] == "archived"
        assert statuses[dup_drop["id"]] == "archived"
        assert statuses[cool_it["id"]] == "cooling"

        # Second run same day skips cleanly
        res2 = await run_chat_dream(db, me, _DreamLLM(), -1002)
        assert res2["skipped"] == "already_done_today"

        # verify_dream_output strips hallucinated src IDs in-place
        ver_only, stats = verify_dream_output(
            dream_payload,
            msg_rows_by_id={m[0]: {"msg_id": m[0], "sender_id": m[1], "is_bot": m[3], "ts": now} for m in msgs},
            active_items_by_id={
                loop_res["id"]: {"kind": "open_loop", "status": "active", "pinned": 0, "authority_tier": 0},
                dup_keep["id"]: {"kind": "fact", "status": "active", "pinned": 0, "authority_tier": 0},
                dup_drop["id"]: {"kind": "fact", "status": "active", "pinned": 0, "authority_tier": 0},
                cool_it["id"]: {"kind": "fact", "status": "active", "pinned": 0, "authority_tier": 0},
            },
            self_memory_since=1000.0,
        )
        assert ver_only["questions"][0]["src"] == [101]  # 999999 stripped!
        assert ver_only["insights"][0]["src"] == [101, 102]  # 888888 stripped!
        assert stats["dropped"] >= 4
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# 4. Phase 4: Unconscious Associations (Focus Decay + Spreading + Cooldown)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_phase4_associations_focus_decay_spreading_and_cooldown(tmp_path: Path) -> None:
    db = await _make_db(tmp_path, "assoc.db")
    me = MemoryEngine(db)
    try:
        await me.ensure_schema()
        for it in SELF_LORE:
            await db.upsert_lore(it["slug"], it["title"], it["aliases"], it["content"], "", "global")
        m1 = await me.upsert_memory_item(
            chat_id=-1003, family="atomic", kind="fact", subject_user_id=10,
            statement="Вася собирал завод в Factorio всю ночь", salience=7,
        )
        m2 = await me.upsert_memory_item(
            chat_id=-1003, family="culture", kind="meme", subject_user_id=0,
            statement="Мем про бесконечный спагетти-конвейер в чате", salience=7,
        )
        await me.conn.execute(
            """INSERT INTO memory_edges(chat_id, src_version, dst_version, edge_type, direction, weight, created_at)
               VALUES(-1003, ?, ?, 'elaborates', 'symmetric', 0.9, ?)""",
            (m1["id"], m2["id"], time.time()),
        )
        await me.conn.commit()
        await me.add_relationship_event(
            chat_id=-1003, user_id=10, kind="inside_joke",
            summary="Шутили про завод и конвейеры", msg_id=77, salience=6,
        )

        ae = AssociationEngine(focus_half_life_sec=600.0, self_lore_cooldown_sec=3600.0, assoc_cooldown_sec=3600.0)
        t0 = time.time()
        ae.observe_message(-1003, "Опять всю ночь сидел в Factorio", ts=t0)
        focus_now = dict(ae.get_active_focus(-1003, now=t0))
        focus_later = dict(ae.get_active_focus(-1003, now=t0 + 600.0))
        assert focus_now.get("factorio", 0) > focus_later.get("factorio", 0) > 0

        # m1 is already shown in System 1 -> 1-hop graph spreads to m2 + episode + self_games!
        res1 = await ae.surface_associations(
            db, me, -1003,
            trigger_text="как там твой завод в Factorio?",
            sender_id=10,
            already_shown_ids={m1["id"]},
            now=t0,
        )
        assert res1.block_text
        assert m2["id"] in res1.item_ids or "спагетти-конвейер" in res1.block_text or "self_games" in res1.self_slugs

        # Mark used after reply -> same items & self_slugs go on cooldown!
        ae.mark_used(-1003, res1, now=t0)
        res2 = await ae.surface_associations(
            db, me, -1003,
            trigger_text="как там твой завод в Factorio?",
            sender_id=10,
            already_shown_ids={m1["id"]},
            now=t0 + 60.0,
        )
        assert not (set(res1.surfaced_keys) & set(res2.surfaced_keys))
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# 5. Phase 5 ("Что зашло" Feedback + Ripe Open Loops) & Web Panel dream_enabled
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_phase5_top_liked_replies_ripe_loops_and_web_panel_dream_switch(tmp_path: Path) -> None:
    db_path = tmp_path / "panel.db"
    s = Settings(db_path=db_path, web_panel_token="tok_v106_test")
    db = Database(db_path)
    await db.connect()
    me = MemoryEngine(db)
    try:
        await me.ensure_schema()
        await db.upsert_chat(-10077, title="PanelChat", chat_type="supergroup")
        await db.save_message(
            chat_id=-10077, msg_id=301, sender_id=1, sender_name="Славик",
            sender_username="", reply_to_msg_id=None, text="Нормальная аргументация, но цифры говорят обратное", is_bot=True,
        )
        await db.upsert_message_reactions(
            chat_id=-10077, msg_id=301, counts={"🔥": 3, "🤣": 2}, peers=[], replace_peers=False,
        )
        top = await db.get_top_liked_bot_replies(-10077, limit=3)
        assert len(top) == 1 and top[0]["msg_id"] == 301 and top[0]["likes"] == 5

        # Ripe open_loop aged 24h is returned; fresh 1h loop is NOT ripe yet
        now = time.time()
        ripe = await me.upsert_memory_item(
            chat_id=-10077, family="atomic", kind="open_loop", subject_user_id=55,
            statement="Обещал показать новый рендер завтра", authored_at=now - 24 * 3600, share_scope="local",
        )
        await me.upsert_memory_item(
            chat_id=-10077, family="atomic", kind="open_loop", subject_user_id=55,
            statement="Только что написал", authored_at=now - 1800, share_scope="local",
        )
        loops = await me.list_ripe_open_loops(-10077)
        assert [l["id"] for l in loops] == [ripe["id"]]

        # LivingEngine integrates yesterday's dream self_day
        await db.set_setting("last_dream_self_day", "[2026-12-06, Чатик] бодро спорили про Factorio")
        fake_llm = type("L", (), {"chat_complete": AsyncMock(return_value={"content": ""})})()
        le = LivingEngine(db, fake_llm, tmp_path, "aux-test", tavily_api_key="")
        dl = await le.get_or_generate_daily_life()
        assert "Factorio" in dl.get("yesterday_echo", "")
        assert "Послевкусие вчерашнего дня" in le.format_daily_life_hint(dl)

        # Web Panel PATCH /api/chats/{chat_id} persists dream_enabled & UI HTML contains the switch!
        bot_stub = type("BotStub", (), {"memory_engine": me, "ref_engine": None, "sandbox": type("SB", (), {"list_sessions": lambda self: []})()})()
        app = create_app(s, db, None, bot_stub)
        headers = {"Authorization": "Bearer tok_v106_test"}
        with TestClient(app) as client:
            r_html = client.get("/", headers=headers)
            assert r_html.status_code == 200
            assert "Ночной сон (память)" in r_html.text and "cdrm_" in r_html.text and "dream_enabled" in r_html.text

            # Default is 0
            ch0 = await db.get_chat(-10077)
            assert int(ch0.get("dream_enabled") or 0) == 0

            # Toggle ON via PATCH
            r_patch = client.patch("/api/chats/-10077", json={"dream_enabled": 1}, headers=headers)
            assert r_patch.status_code == 200
            ch1 = await db.get_chat(-10077)
            assert int(ch1.get("dream_enabled") or 0) == 1

            # Toggle OFF via PATCH
            r_patch2 = client.patch("/api/chats/-10077", json={"dream_enabled": 0}, headers=headers)
            assert r_patch2.status_code == 200
            ch2 = await db.get_chat(-10077)
            assert int(ch2.get("dream_enabled") or 0) == 0
    finally:
        await db.close()
