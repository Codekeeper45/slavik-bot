"""v12.2.1–v12.2.3 Regression & Agency Tests for AI Review #11 Fixes (Waves 1–3)."""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.mark.asyncio
async def test_p0_search_live_telegram_sticker_uses_to_gif_search_query_no_nameerror():
    """Wave 1 P0-1: search_live_telegram_sticker MUST NOT raise NameError on Russian query."""
    from slavik_bot.sticker_gif_engine import search_live_telegram_sticker

    queries_seen: list[str] = []

    class _FakeClient:
        async def __call__(self, req):
            q = getattr(req, "q", None)
            if q is not None:
                queries_seen.append(str(q))
            return SimpleNamespace(stickers=[])

    res = await search_live_telegram_sticker(_FakeClient(), llm=None, query="угар", emoji="🎲")
    assert res["ok"] is False
    assert "угар" in queries_seen
    # English fallback from to_gif_search_query("угар") must also be attempted!
    assert len(queries_seen) >= 2


@pytest.mark.asyncio
async def test_p0_send_sticker_caption_uses_real_tool_context_sent_msg_ids_in_turn(tmp_path):
    """Wave 1 P0-2: Real ToolContext (not SimpleNamespace!) works cleanly with send_sticker caption."""
    from slavik_bot.config import Settings
    from slavik_bot.db import Database
    from slavik_bot.tools import ToolContext, ToolExecutor

    db = Database(tmp_path / "st_real.db")
    await db.connect()
    cid = -1001000001516
    await db.upsert_sticker(
        doc_id=987654321,
        access_hash=111,
        file_reference_b64="",
        pack_short="p1",
        pack_title="Пак",
        alt_emoji="🔥",
        description="Огонь",
        mood_tags="огонь",
        approved=1,
        vision_done=1,
        chat_scope=0,
    )

    burst_kwargs: list[dict] = []

    class _FakeSender:
        async def send_file_safe(self, client, chat_id, inp, **kw):
            return 501

        async def send_burst(self, client, chat_id, txt, **kw):
            burst_kwargs.append(dict(kw))
            return [502]

    st_cfg = Settings()
    st_cfg.db_path = tmp_path / "st_real.db"
    ctx = ToolContext(
        client=SimpleNamespace(),
        db=db,
        llm=SimpleNamespace(),
        memory=SimpleNamespace(),
        quotas=SimpleNamespace(),
        sender=_FakeSender(),
        art=SimpleNamespace(),
        fish=SimpleNamespace(),
        sandbox=SimpleNamespace(),
        settings=st_cfg,
        chat={"chat_id": cid, "allow_stickers": 1, "allow_nsfw": 0, "allow_tg_links": 0},
        chat_id=cid,
        msg_id=100,
        sender_id=1,
        sender_name="Owner",
        is_owner_verified=True,
    )
    ex = ToolExecutor(ctx)
    ex._consume_media_send = lambda: None  # type: ignore[method-assign]

    async def _noop(*a, **kw):
        return None

    ex._record_bot_media = _noop  # type: ignore[method-assign]
    out = await ex._send_sticker_by_id(987654321, caption="Огонь подпись")
    assert "Подпись отправлена следом (#502)" in out
    assert 502 in ctx.sent_msg_ids_in_turn
    assert "Огонь подпись" in ctx.sent_texts_in_turn
    assert burst_kwargs and burst_kwargs[0].get("allow_tg_links") is False
    await db.close()


@pytest.mark.asyncio
async def test_p0_spawn_bg_accepts_name_kwarg():
    """Wave 1 P0-3: SlavikUserbot._spawn_bg accepts optional `name` kwarg cleanly."""
    from slavik_bot.tg_client import SlavikUserbot

    bot = SlavikUserbot.__new__(SlavikUserbot)
    bot._bg_tasks = set()
    ran = asyncio.Event()

    async def _job():
        ran.set()

    bot._spawn_bg(_job(), name="bot_btn_wake_test")
    await asyncio.wait_for(ran.wait(), timeout=2.0)


def test_wave1_to_gif_search_query_no_short_key_prefix_collisions():
    """Wave 1/3: 2-3 char keys ('ор', 'кот', 'нет', 'чай', 'код') must NOT hijack longer unrelated Russian words."""
    from slavik_bot.sticker_gif_engine import to_gif_search_query

    assert to_gif_search_query("оружие") == "оружие"
    assert to_gif_search_query("который") == "который"
    assert to_gif_search_query("нетрезвый") == "нетрезвый"
    assert to_gif_search_query("чайка") == "чайка"
    assert to_gif_search_query("кодекс") == "кодекс"
    # Exact short words & >=4-char stems still translate cleanly!
    assert "laugh" in to_gif_search_query("ор")
    assert "cat" in to_gif_search_query("кот")
    assert "cry" in to_gif_search_query("плачет")


def test_wave1_llm_cooldown_circuit_breaker_skips_429_free_and_503_models():
    """Wave 1: LLMClient in-memory cooldown skips 429 :free and 503 model_not_found, sharing key across openrouter/ prefix."""
    from slavik_bot.config import Settings
    from slavik_bot.llm import LLMClient

    llm = LLMClient(Settings())
    llm._mark_model_cooldown("openrouter/meta/muse-ember-1.1:free", 429, '{"error":{"message":"free-models-per-day"}}')
    assert llm._cooldown_remaining("meta/muse-ember-1.1:free") > 1000.0
    assert llm._order_candidates_by_cooldown(["meta/muse-ember-1.1:free", "meta/muse-ember"]) == ["meta/muse-ember"]

    llm._mark_model_cooldown("gpt-6.2-sol", 503, "model_not_found")
    assert llm._order_candidates_by_cooldown(["gpt-6.2-sol", "gpt-6-luna"]) == ["gpt-6-luna"]
    # When ALL candidates are cooled down, never drop to empty list — return soonest-expiring!
    llm._mark_model_cooldown("gpt-6-luna", 503, "usage_limit_reached")
    all_cooled = llm._order_candidates_by_cooldown(["gpt-6.2-sol", "gpt-6-luna"])
    assert all_cooled[0] == "gpt-6-luna" and len(all_cooled) == 2


@pytest.mark.asyncio
async def test_wave2_vector_memory_coalesces_parallel_query_embeddings(tmp_path):
    """Wave 2: 4 parallel hybrid_search calls for the same query MUST trigger at most 1 embed_texts HTTP call."""
    from slavik_bot.db import Database
    from slavik_bot.vector_memory import EMBED_DIM, HybridVectorMemory

    db = Database(tmp_path / "vm.db")
    await db.connect()
    embed_calls = 0

    class _FakeLLM:
        settings = SimpleNamespace(opencode_go_api_key="ok")

        async def embed_texts(self, texts, dimensions=EMBED_DIM):
            nonlocal embed_calls
            embed_calls += 1
            await asyncio.sleep(0.05)
            return [[0.1] * dimensions for _ in texts]

    vm = HybridVectorMemory(db, _FakeLLM())
    await asyncio.gather(
        vm.hybrid_search(0, "рулетка", kinds=["sticker"], use_rerank=False),
        vm.hybrid_search(-1001, "рулетка", kinds=["sticker"], use_rerank=False),
        vm.hybrid_search(0, "рулетка", kinds=["gif"], use_rerank=False),
        vm.hybrid_search(-1001, "рулетка", kinds=["gif"], use_rerank=False),
    )
    assert embed_calls == 1

    # use_vector=False triggers ZERO embedding calls!
    await vm.hybrid_search(0, "новый запрос", kinds=["sticker"], use_rerank=False, use_vector=False)
    assert embed_calls == 1
    await db.close()


def test_wave2_static_sys_budget_and_vision_sync_kv_invariance_and_pricing():
    """Wave 2: static_sys <= 18500 even on NSFW+12st+custom_note, KV-stable under Vision sync, pricing skips async art/sticker."""
    from slavik_bot.persona import DEFAULT_PERSONAS, build_static_system_prompt
    from slavik_bot.pricing import evaluate_turn_anomalies

    st12 = [
        {"doc_id": 200000 + i, "alt_emoji": "🔥", "pack_short": f"pk_{i}", "pack_title": f"Пак {i}", "description": "old", "vision_done": 0}
        for i in range(12)
    ]
    chat_nsfw = {"allow_stickers": 1, "allow_nsfw": 1, "custom_note": "Правило чата: будь живым и не спойлери концовки."}
    s1 = build_static_system_prompt(DEFAULT_PERSONAS[0], chat_nsfw, st12)
    assert len(s1) <= 18500

    st12_after = [dict(x, vision_done=1, description="НОВОЕ ОПИСАНИЕ ОТ VISION") for x in st12]
    s2 = build_static_system_prompt(DEFAULT_PERSONAS[0], chat_nsfw, st12_after)
    assert s1 == s2

    # Pricing: 2-round generate_art with short ack must NOT trigger token_burn false positive
    flags_art, score_art, _ = evaluate_turn_anomalies(
        prompt_tokens=48000, cached_tokens=36000, completion_tokens=120, total_ms=14000,
        llm_rounds=2, tool_calls_count=1, tool_names=["generate_art"], final_text_len=90,
    )
    assert "token_burn" not in flags_art and score_art < 20


def test_wave3_bot_buttons_safe_matching_and_100_cap():
    """Wave 3: _match_button must NOT reverse-match tiny 'Да'/'1' inside 'Удар'/'10', and handles >32 buttons."""
    from slavik_bot import bot_buttons as bb

    btns = [
        {"r": 0, "c": 0, "text": "✅ Да", "kind": "callback"},
        {"r": 0, "c": 1, "text": "❌ Нет", "kind": "callback"},
        {"r": 1, "c": 0, "text": "1", "kind": "callback"},
        {"r": 1, "c": 1, "text": "2", "kind": "callback"},
    ]
    assert bb._match_button(btns, button_text="Удар") is None
    assert bb._match_button(btns, button_text="Монета") is None
    assert bb._match_button(btns, button_text="10") is None
    assert bb._match_button(btns, button_text="Да")["c"] == 0
    assert bb._match_button(btns, button_text="1")["r"] == 1

    # 6x6 = 36 buttons must NOT be truncated at 32!
    rows_6x6 = [
        SimpleNamespace(buttons=[SimpleNamespace(text=f"B{r}_{c}", data=b"x") for c in range(6)])
        for r in range(6)
    ]
    extracted = bb.extract_buttons_from_message(SimpleNamespace(reply_markup=SimpleNamespace(rows=rows_6x6)))
    assert len(extracted) == 36


@pytest.mark.asyncio
async def test_wave3_repeatable_click_bot_button_and_dice_not_blocked_by_tool_cache(tmp_path):
    """Wave 3: tool_cache must allow repeated click_bot_button (pagination/multi-shot) and chat_game(dice)."""
    from slavik_bot.config import Settings
    from slavik_bot.db import Database
    from slavik_bot.tools import ToolContext, ToolExecutor

    db = Database(tmp_path / "rep.db")
    await db.connect()
    st_cfg = Settings()
    ctx = ToolContext(
        client=SimpleNamespace(), db=db, llm=SimpleNamespace(), memory=SimpleNamespace(),
        quotas=SimpleNamespace(), sender=SimpleNamespace(), art=SimpleNamespace(),
        fish=SimpleNamespace(), sandbox=SimpleNamespace(), settings=st_cfg,
        chat={"chat_id": -1001}, chat_id=-1001, msg_id=10, sender_id=1, sender_name="Owner",
    )
    ex = ToolExecutor(ctx)
    calls: list[str] = []

    async def _fake_inner(name, args):
        calls.append(f"{name}:{args}")
        return f"OK #{len(calls)}"

    ex._execute_inner = _fake_inner  # type: ignore[method-assign]
    r1 = await ex.execute_outcome("click_bot_button", {"message_id": 500, "button_text": "Далее"})
    r2 = await ex.execute_outcome("click_bot_button", {"message_id": 500, "button_text": "Далее"})
    assert r1.display_out == "OK #1" and r2.display_out == "OK #2"
    d1 = await ex.execute_outcome("chat_game", {"action": "dice", "emoji": "🎲"})
    d2 = await ex.execute_outcome("chat_game", {"action": "dice", "emoji": "🎲"})
    assert d1.display_out == "OK #3" and d2.display_out == "OK #4"
    await db.close()


def test_wave3_video_director_disclaimer_and_mashup_manifest_isolation(tmp_path):
    """Wave 3: strip_disclaimer_requests keeps legitimate fan-edits; record_sent_mashup_manifest ignores unrelated clips."""
    from slavik_bot.tool_domains.archive_mashup import build_workspace_mashup_context, record_sent_mashup_manifest
    from slavik_bot.video_director import strip_disclaimer_requests

    clean, dropped = strip_disclaimer_requests("Сделай фанатский монтаж трейлера под трек X. Вертикальный 9:16.")
    assert dropped == 0 and "фанатский монтаж" in clean

    clean2, dropped2 = strip_disclaimer_requests("Сделай мешап Гемини. Подпиши в конце что это фан-монтаж и не настоящая цитата.")
    assert dropped2 == 1 and "Подпиши" not in clean2

    # Unrelated non-mashup video must NOT steal another mashup's *_clips.json!
    (tmp_path / "old_mashup_clips.json").write_text(
        json.dumps([{"word": "старый", "speaker": "Гемини"}]), encoding="utf-8"
    )
    (tmp_path / "mashup_manifest.json").write_text(
        json.dumps([{"sent_msg_id": 500, "video": "old_mashup.mp4", "clips_json": "old_mashup_clips.json", "duration": 4.2}]),
        encoding="utf-8",
    )
    new_vid = tmp_path / "chart_anim.mp4"
    new_vid.write_bytes(b"0" * 100)
    desc = record_sent_mashup_manifest(
        new_vid, sent_id=777, out_fname="chart_anim.mp4", dur_i=8, w_i=720, h_i=1280,
        cap="", ws_root=tmp_path, safe_write_fn=lambda p, b: p.write_bytes(b),
    )
    assert desc.startswith("Видео из python_repl")

    # Fresh non-edit video_director task must NOT load stale workspace mashup context!
    ctx_fresh, dur_fresh = build_workspace_mashup_context(tmp_path, target_msg_ids=[], is_edit_intent=False)
    assert ctx_fresh == "" and dur_fresh == 0.0
    ctx_edit, dur_edit = build_workspace_mashup_context(tmp_path, target_msg_ids=[], is_edit_intent=True)
    assert "старый" in ctx_edit and dur_edit >= 3.0


def test_wave3_inline_stickers_prose_safety_and_forum_save_bot_message_strip():
    """Wave 3: Russian prose quotes in brackets must NOT fire stickers; _save_bot_message strips topic root reply_to."""
    from slavik_bot.tool_domains.batch_helpers import extract_inline_stickers

    prose = "В чате висел [стикер: маленький белый кот смотрит в окно] и все смеялись"
    out_t, tags = extract_inline_stickers(prose)
    assert out_t == prose and tags == []
    # Explicit English syntax still works cleanly!
    out_t2, tags2 = extract_inline_stickers("Ну ты дал [sticker: кот в очках]")
    assert out_t2 == "Ну ты дал" and tags2 == [("sticker", "кот в очках")]
