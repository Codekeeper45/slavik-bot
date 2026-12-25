"""v35.9 regression tests:
1. Emotion engine transitions: E1 Turn 2 (flustered -> melancholy + philosophical) & PAIRS['flustered'];
   E3 Turn 1 adult flirty/lust probability-split tie-break.
2. Persona self-identity guard (#1276306) & CHAT_RHYTHM anti-office clichés & stray foreign token sanitizer.
3. Sticker zombie demotion + InputStickerSetID refresh + discovered_sticker_packs promotion +
   Sticker Pack Harvester (SFW fail-closed safety & NSFW chat_scope isolation).
4. Passive Chat Observer: zero-LLM flood skip, density filter, strict src_msg_id & user_id verifier,
   erasure fence enforcement, and DB persistence into memory_items + daily_pulse.
"""
from __future__ import annotations

import base64
import io
import json
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from slavik_bot.db import Database
from slavik_bot.emotion_engine import advance, decay, freeze, parse_answers
from slavik_bot.memory_engine.bg_observer import (
    run_passive_chat_observer,
    score_message_info_density,
    select_dense_window,
    verify_observer_output,
)
from slavik_bot.memory_engine.engine import MemoryEngine
from slavik_bot.persona import DEFAULT_PERSONAS
from slavik_bot.personality_facets import PAIRS
from slavik_bot.sticker_gif_engine import harvest_discovered_sticker_packs, search_stickers_hybrid
from slavik_bot.style_coach import CHAT_RHYTHM
from slavik_bot.tools import ToolContext, ToolExecutor
from slavik_bot.typos import sanitize_stray_foreign_tokens


def test_emotion_e1_turn2_flustered_to_melancholy_and_philosophical():
    assert "philosophical" in PAIRS["flustered"]

    # Turn 1: flustered activates (u=0.598, p=0.72)
    s0 = decay({}, 0)
    s1 = advance(s0, ("flustered", "hold", 0.598, False, False, 0.72, 0.20))
    assert "flustered" in s1["active"]

    # Turn 2: melancholy + philosophical (exact shadow exam E1 Turn 2 signal: u=0.568, p_a=0.68, p_f=0.64)
    s2 = advance(s1, ("melancholy", "philosophical", 0.568, False, False, 0.68, 0.64))
    assert "melancholy" in s2["active"], f"Expected melancholy to enter on Turn 2, got {s2}"
    assert "philosophical" in s2["active"], f"Expected philosophical to enter on Turn 2, got {s2}"

    ta = freeze(s2, "hybrid", 501)
    card_ids = [k for k, _ in ta.levels]
    assert "melancholy" in card_ids and "philosophical" in card_ids


def test_emotion_e3_turn1_adult_flirt_probability_split_tiebreak():
    answers = {
        "affect": {"probabilities": {"lust": 0.41, "warm": 0.35, "hold": 0.24}},
        "facet": {"probabilities": {"flirty": 0.39, "crush": 0.35, "hold": 0.26}},
        "strength": {"score": 1.8},
        "restraint": {"noul": 0.05},
        "romantic_pull": {"noul": 0.68},
        "lust_pull": {"noul": 0.78},
    }
    a, f, u, stop, mutual, p_a, p_f = parse_answers(answers, adult=True)
    assert stop is False and mutual is True
    assert a == "lust", f"Expected lust tie-break, got {a}"
    assert f == "flirty", f"Expected flirty tie-break, got {f}"


def test_persona_identity_rhythm_and_stray_armenian_sanitizer():
    from slavik_bot.persona import build_dynamic_context_block

    dyn = build_dynamic_context_block(
        chat={"chat_id": -1001, "title": "Чат", "chat_type": "group"},
        owner_id=1,
        owner_username="Embir1",
        sender_id=10,
        sender_name="Макс",
        sender_username="max",
        summary_row={},
        matched_lore=[],
        active_model="gpt-6.1-terra",
    )
    assert "кто тебя создал" in dyn.lower() and "openai" in dyn.lower()
    assert "корпоратив" in CHAT_RHYTHM and "справочную" in CHAT_RHYTHM and "протокол допроса" in CHAT_RHYTHM
    assert "ролевых ремарок" in CHAT_RHYTHM

    # Stray Armenian glitch token observed in E1 Turn 1
    cleaned = sanitize_stray_foreign_tokens(
        "Я даже на секунду завис. Пасиба, Артём, мне правда приятно это слышать. С вами тут хорошо արձ",
        context_text="славик, спасибо тебе",
    )
    assert "արձ" not in cleaned
    assert cleaned.endswith("С вами тут хорошо")


@pytest.mark.asyncio
async def test_zombie_sticker_demotion_and_input_stickerset_id_refresh(tmp_path: Path):
    db = Database(tmp_path / "st.db")
    await db.connect()
    try:
        old_ts = time.time() - 7200.0
        # 1. Insert legacy zombie chat sticker (numeric pack_short, set_id=0, >1h old)
        await db.upsert_sticker(
            doc_id=1001, access_hash=111, file_reference_b64=base64.b64encode(b"old").decode(),
            pack_short="4706703631448014844", pack_title="4706703631448014844",
            alt_emoji="🤨", description="Подозрительно прищурился кот", mood_tags="подозрительно прищурился",
            chat_scope=-1002008269986, vision_done=1,
        )
        await db.conn.execute("UPDATE stickers SET created_at = ? WHERE doc_id = 1001", (old_ts,))
        await db.conn.commit()
        # 2. Insert healthy account sticker with real short_name + set_id
        await db.upsert_sticker(
            doc_id=2002, access_hash=222, file_reference_b64=base64.b64encode(b"ok").decode(),
            pack_short="Lilpussi2004", pack_title="Котики",
            alt_emoji="🤨", description="Подозрительно прищурился полосатый кот", mood_tags="подозрительно прищурился",
            chat_scope=0, vision_done=1, set_id=5555, set_access_hash=9999,
        )
        rows = await db.search_stickers(query="подозрительно прищурился", chat_id=-1002008269986, limit=5)
        assert rows[0]["doc_id"] == 2002, f"Healthy pack sticker must beat legacy zombie! Got {[r['doc_id'] for r in rows]}"

        hyb_rows, _ = await search_stickers_hybrid(db, None, query="подозрительно прищурился", chat_id=-1002008269986, limit=5, use_vector=False)
        assert hyb_rows[0]["doc_id"] == 2002

        # 3. Verify _refresh_sticker_ref uses InputStickerSetID when set_id & set_access_hash are present
        await db.upsert_sticker(
            doc_id=3003, access_hash=333, file_reference_b64=base64.b64encode(b"expired").decode(),
            pack_short="999999999999", pack_title="999999999999",
            alt_emoji="😂", description="Смешной кот", mood_tags="смех",
            chat_scope=-1002008269986, vision_done=1, set_id=77777, set_access_hash=88888,
        )
        captured_reqs = []

        async def fake_client(req):
            captured_reqs.append(req)
            return SimpleNamespace(
                set=SimpleNamespace(id=77777, access_hash=88888, short_name="real_cats_pack", title="Реальные коты"),
                documents=[SimpleNamespace(id=3003, access_hash=334, file_reference=b"fresh_ref_bytes")],
            )

        ctx = ToolContext(
            client=fake_client, db=db, llm=None, memory=None, sender=None,
            quotas=None, art=None, fish=None, sandbox=None, settings=SimpleNamespace(db_path=tmp_path / "st.db"),
            chat_id=-1002008269986, chat={"chat_id": -1002008269986},
            sender_id=1, sender_name="u", msg_id=1, is_dm=False,
        )
        ex = ToolExecutor(ctx)
        row3 = await db.get_sticker(3003)
        fresh_doc = await ex._refresh_sticker_ref(row3)
        assert fresh_doc is not None and fresh_doc.file_reference == b"fresh_ref_bytes"
        assert type(captured_reqs[0].stickerset).__name__ == "InputStickerSetID"
        assert captured_reqs[0].stickerset.id == 77777 and captured_reqs[0].stickerset.access_hash == 88888
        updated3 = await db.get_sticker(3003)
        assert updated3["pack_short"] == "real_cats_pack" and updated3["pack_title"] == "Реальные коты"

        # Legacy numeric pack_short with set_id=0 must return None cleanly instead of throwing StickersetInvalidError
        row1 = await db.get_sticker(1001)
        assert await ex._refresh_sticker_ref(row1) is None
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_discovered_pack_promotion_and_harvester_safety_and_scope(tmp_path: Path):
    db = Database(tmp_path / "hv.db")
    await db.connect()
    try:
        # 1 sighting from 1 regular user -> 'seen' (not queued yet)
        r1 = await db.record_discovered_sticker_pack(
            set_id=42001, set_access_hash=92001, chat_id=-1001, sender_id=10, allow_nsfw=False
        )
        assert r1["status"] == "seen"
        # 2nd different sender -> promoted to 'queued'!
        r2 = await db.record_discovered_sticker_pack(
            set_id=42001, set_access_hash=92001, chat_id=-1001, sender_id=11, allow_nsfw=False
        )
        assert r2["status"] == "queued"

        # NSFW pack sent by owner -> queued immediately, MUST keep chat_scope=-1009 (never 0!)
        r_nsfw = await db.record_discovered_sticker_pack(
            set_id=42002, set_access_hash=92002, chat_id=-1009, sender_id=99, allow_nsfw=True, is_owner=True
        )
        assert r_nsfw["status"] == "queued"

        # Build valid PNG bytes for fake Telethon downloads
        buf = io.BytesIO()
        Image.new("RGBA", (128, 128), (120, 180, 240, 255)).save(buf, format="PNG")
        png_bytes = buf.getvalue()

        class FakeClient:
            async def __call__(self, req):
                sid = getattr(req.stickerset, "id", 0)
                if sid == 42001:
                    return SimpleNamespace(
                        set=SimpleNamespace(id=42001, access_hash=92001, short_name="cute_sfw_pack", title="Милые коты"),
                        packs=[SimpleNamespace(emoticon="😸", documents=[501, 502])],
                        documents=[
                            SimpleNamespace(id=501, access_hash=1, file_reference=b"r1", mime_type="image/png", size=len(png_bytes), thumbs=[], attributes=[]),
                            SimpleNamespace(id=502, access_hash=2, file_reference=b"r2", mime_type="image/png", size=len(png_bytes), thumbs=[], attributes=[]),
                        ],
                    )
                return SimpleNamespace(
                    set=SimpleNamespace(id=42002, access_hash=92002, short_name="spicy_nsfw_pack", title="18+ Пак"),
                    packs=[SimpleNamespace(emoticon="🔥", documents=[601])],
                    documents=[
                        SimpleNamespace(id=601, access_hash=3, file_reference=b"r3", mime_type="image/png", size=len(png_bytes), thumbs=[], attributes=[]),
                    ],
                )

            async def download_media(self, doc, **kw):
                return png_bytes

        # Priority=10 NSFW pack (42002) harvests FIRST; SFW pack (42001) harvests SECOND (tile 1 safe, tile 2 unsafe)
        fake_llm = SimpleNamespace(
            vision_describe=AsyncMock(
                side_effect=[
                    json.dumps({"1": {"desc": "Горячий стикер для 18+ чата", "ocr": "", "tags": "огонь флирт"}}),
                    json.dumps({"1": {"desc": "Смешной кот жмурится", "ocr": "", "tags": "кот смех", "safe": True},
                                "2": {"desc": "Непристойная картинка", "ocr": "", "tags": "18+", "safe": False}}),
                ]
            )
        )
        fake_settings = SimpleNamespace(owner_id=99, default_aux_model="custom/deepseek-v4.1-flash-1017", custom_llm_api_key="", custom_llm_base_url="")

        # First tick harvests priority=10 NSFW pack -> isolated strictly to chat_scope=-1009!
        # Wait: let's harvest BOTH (max_packs_per_tick=2)
        res = await harvest_discovered_sticker_packs(
            FakeClient(), db, fake_llm, fake_settings, vec_mem=None,
            max_packs_per_tick=2, max_packs_per_day=5, enable_ocr=False,
        )
        assert res["packs_synced"] == 2
        # Check NSFW sticker 601 is strictly chat_scope=-1009 (never global!)
        st601 = await db.get_sticker(601)
        assert st601 is not None and st601["chat_scope"] == -1009 and st601["set_id"] == 42002
        # Check SFW pack: 501 saved (safe=True), 502 dropped (safe=False)!
        st501 = await db.get_sticker(501)
        st502 = await db.get_sticker(502)
        assert st501 is not None and st501["pack_short"] == "cute_sfw_pack" and st501["set_access_hash"] == 92001
        assert st502 is None, "Unsafe SFW tile MUST be skipped fail-closed!"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_passive_chat_observer_flood_skip_verifier_and_persistence(tmp_path: Path):
    db = Database(tmp_path / "obs.db")
    await db.connect()
    me = MemoryEngine(db)
    await me.ensure_schema()
    cid = -100777
    await db.upsert_chat(cid, "Тест Чат")
    await db.update_chat(cid, enabled=1)
    try:
        # 1. Pure flood (40 short "ахах / ок" messages) -> ZERO LLM calls & cursor advances!
        now = time.time()
        for i in range(1, 41):
            await db.save_message(cid, i, 100 + (i % 3), "Юзер", "", None, "ахахах ок", ts=now - 100 + i)
        fake_llm = SimpleNamespace(chat_complete=AsyncMock())
        r_flood = await run_passive_chat_observer(db, me, fake_llm, cid)
        assert r_flood["skipped"] == "zero_signal_flood"
        assert fake_llm.chat_complete.await_count == 0
        assert await db.get_setting(f"bg_observer_cursor_{cid}") == "40"

        # 2. High-signal messages (forwarded news + substantive lore + reactions) -> 1 LLM call + strict verifier!
        await db.set_setting(f"bg_observer_last_ts_{cid}", "0")
        await db.save_message(
            cid, 41, 201, "Саша", "", None,
            "[переслано из канала Новости] Вышла новая версия движка Godot 4.5 с поддержкой Wayland https://godotengine.org",
            ts=now - 10,
        )
        await db.save_message(
            cid, 42, 202, "Коля", "", 41,
            "Кстати, меня теперь зовут КиберКоля, я вчера переехал в Алматы и начал пилить свой мод на майнкрафт",
            ts=now - 5,
        )
        # Put an erasure fence on user 203 to ensure fenced user cannot be written
        await me.conn.execute(
            "INSERT INTO memory_erasure_fences(chat_id, user_id, cutoff_ts, created_at) VALUES(?, ?, ?, ?)",
            (cid, 203, now + 100, now),
        )
        await me.conn.commit()

        llm_reply = json.dumps({
            "people": [
                {"user_id": 202, "fact": "Коля просит звать его КиберКоля, переехал в Алматы и делает мод на Minecraft", "cues": ["КиберКоля", "Алматы"], "src_msg_id": 42},
                {"user_id": 202, "fact": "Выдуманный факт с фейковым ID сообщения", "cues": ["фейк"], "src_msg_id": 99999},
                {"user_id": 203, "fact": "Забытый юзер под забором", "cues": ["забор"], "src_msg_id": 42},
            ],
            "facts_and_memes": [
                {"family": "culture", "statement": "В чате обсуждали выход Godot 4.5 с поддержкой Wayland", "cues": ["Godot", "Wayland"], "src_msg_id": 41},
                {"family": "atomic", "statement": "Галлюцинация без реального msg_id", "cues": ["нет"], "src_msg_id": 12345},
            ],
            "pulse_update": "В чате обсуждали релиз Godot 4.5 и переезд Коли в Алматы.",
        })
        fake_llm2 = SimpleNamespace(chat_complete=AsyncMock(return_value={"content": llm_reply}))
        r_obs = await run_passive_chat_observer(db, me, fake_llm2, cid)
        assert r_obs["ok"] is True and not r_obs.get("skipped")
        assert r_obs["applied"] == {"people": 1, "facts_and_memes": 1, "pulse_updated": 1}
        assert r_obs["vstats"]["dropped_bad_msg"] == 2
        assert r_obs["vstats"]["dropped_bad_user"] == 1

        # Verify persisted in memory_items strictly with share_scope='local' and in chat_summaries.daily_pulse!
        cur = await me.ro_conn.execute(
            "SELECT family, subject_user_id, statement, share_scope FROM memory_items WHERE scope_chat_id = ? AND status = 'active'",
            (cid,),
        )
        items = [dict(r) for r in await cur.fetchall()]
        assert len(items) == 2
        assert all(it["share_scope"] == "local" for it in items)
        summ = await db.get_summary(cid)
        assert "Godot 4.5" in str(summ.get("daily_pulse") or "")
    finally:
        await db.close()


def test_v3591_completeness_principle_and_advisor_schema():
    from pathlib import Path
    from slavik_bot.persona import build_dynamic_context_block
    from slavik_bot.tool_domains.schemas import TOOL_SCHEMAS

    dyn = build_dynamic_context_block(
        chat={"chat_id": -1001916888751, "title": "Шарис Тим", "chat_type": "supergroup"},
        owner_id=1001,
        owner_username="embro",
        sender_id=2002,
        sender_name="Фам Суль",
        sender_username="famsul",
        summary_row={},
        matched_lore=[],
        forum_topics=[{"topic_id": 1, "title": "General"}, {"topic_id": 42, "title": "Мемы"}],
    )
    assert "Принцип полноты" in dyn
    assert "ориентиры" in dyn
    assert "topic_ids=['all']" in dyn

    gen_art = next(t for t in TOOL_SCHEMAS if t["function"]["name"] == "generate_art")
    comp_prop = gen_art["function"]["parameters"]["properties"]["composition"]
    assert comp_prop["enum"] == ["solo", "creative", "muse", "glm"]
    desc = str(comp_prop.get("description") or "")
    for token in ("solo", "creative", "muse", "glm"):
        assert token in desc

    root = Path(__file__).resolve().parent.parent
    art_skill = (root / "skills" / "art_and_references.md").read_text(encoding="utf-8")
    assert "Gemini 4 Helium" in art_skill and "GLM 5.3 Flash" in art_skill and 'composition="muse"' in art_skill
    research_skill = (root / "skills" / "deep_research_and_context.md").read_text(encoding="utf-8")
    assert "Главный принцип полноты" in research_skill and 'topic_ids=["all"]' in research_skill
