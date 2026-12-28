"""Wave 1. Real local SQLite and JS, intercepted provider and Telegram boundaries."""
import asyncio
import base64
import hashlib
import inspect
import io
import json
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import httpx
import pytest
from PIL import Image

from slavik_bot import analysis_jobs, art_evidence, art_lessons, background_tasks
from slavik_bot import emotion_engine as em, free_web_search as search, llm as routes, style_coach as sc
from slavik_bot.art_pipeline import ArtJob, ArtPipeline
from slavik_bot.commands import CommandHandler
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.llm import LLMClient, current_ihkdev_safety_scope as scope, ihkdev_safety_scope
from slavik_bot.media_gate import sniff_media_kind
from slavik_bot.memory import MemoryManager
from slavik_bot.memory_engine import MemoryEngine
from slavik_bot.memory_engine.afterthought import run_chat_afterthought
from slavik_bot.memory_engine.bg_observer import run_passive_chat_observer
from slavik_bot.memory_engine.dream import run_chat_dream
from slavik_bot.persona import DEFAULT_PERSONAS
from slavik_bot.pricing import estimate_usage_cost
from slavik_bot.sticker_pack import SlavikStickerPackManager
from slavik_bot.telemetry import current_scope
from slavik_bot.tg_client import SlavikUserbot
from slavik_bot.tool_domains import browser, browser_agent, browser_files
from slavik_bot.tools import ToolContext, ToolExecutor
from slavik_bot.web_panel import create_app

ROOT = Path(__file__).resolve().parents[1]
STRICT = "custom/gemini-4-helium"
Q, DS, K = "custom/qwen3.8-max-0902", "custom/deepseek-v4.1-flash-1214", "custom/kimi-k3.1-pro"
BASE = "https://api.ikhdev.net/v1"
MSG = [{"role": "user", "content": "Как дела?"}]


@pytest.fixture
async def db(tmp_path):
    conn = Database(tmp_path / "wave.db")
    await conn.connect()
    try:
        for cid in (-1, -2):
            await conn.update_chat(cid, enabled=1, allow_nsfw=int(cid == -2))
            await conn.save_message(cid, 1, 7, "Embro", "", None, "Проверка чата")
        yield conn
    finally:
        await conn.close()


@pytest.fixture
async def llm(tmp_path):
    models = ",".join(m.split("/")[1] for m in [STRICT, Q, DS, K])
    llm = LLMClient(Settings(custom_llm_base_url=BASE, custom_llm_api_key="local",
                             custom_llm_models=models, google_genai_api_keys=(), opencode_go_api_key="",
                             openrouter_api_key="", cliproxy_api_key="", muse_image_api_key="",
                             db_path=tmp_path / "wave.db", web_panel_token="test"))
    llm._provider_post = AsyncMock(side_effect=AssertionError("unplanned request"))
    try:
        yield llm
    finally:
        await llm.close()


def reply(content="ответ", finish="stop"):
    return httpx.Response(200, json={"choices": [{"message": {"content": content}, "finish_reason": finish}]})


def picture(fmt="PNG"):
    buf = io.BytesIO()
    Image.new("RGB", (64, 48), "green").save(buf, fmt)
    return buf.getvalue()


@pytest.mark.parametrize("adult,outer", [(True, False), (False, True), (False, False)])
async def test_native_video_unverified_never_posted(llm, adult, outer):
    raw = b"x" * 500
    llm._prepare_video_for_tinsel = AsyncMock(return_value=(raw, "video/mp4", {}))
    llm._build_timestamped_contact_sheet = AsyncMock(return_value=None)
    with ihkdev_safety_scope(allow_nsfw=outer):
        out = await llm.video_describe(raw, model=STRICT, include_audio=False, allow_nsfw=adult)
    assert out["fallback_reason"] == ("chat_allow_nsfw" if adult or outer else "video_unverified")
    llm._provider_post.assert_not_awaited()


async def test_sixth_image_and_verifier_fail_closed(llm):
    refs = [(bytes([i]), "image/png") for i in range(6)]
    check = llm._ihkdev_aup_risk_reason
    assert await check([], inline_images=refs) == "image_no_verifier"
    llm.settings.google_genai_api_keys = ("test",)
    llm._google_key_cooldowns[(0, "gemini-decision-2")] = time.monotonic() + 60
    assert await check([], inline_images=refs) == "image_no_verifier"
    llm._google_key_cooldowns.clear()
    for invalid in (None, "0", False, -1, 1.1, float("nan"), {}, []):
        ans = {} if invalid is None else {"noul": invalid}
        llm._call_google_decisions = AsyncMock(return_value={"answers": {"ihkdev_aup_risk": ans}})
        assert await check([], inline_images=refs) == "verifier_invalid"
    images = [{"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(b).decode()}}
              for b, _ in refs]
    llm._call_google_decisions = AsyncMock(return_value={"answers": {"ihkdev_aup_risk": {"noul": 0.8}}})
    assert (await check([{"role": "user", "content": images}])).startswith("decisions_aup_risk")
    assert [base64.b64decode(p["data"]) for p in llm._call_google_decisions.await_args.args[0]] == [b for b, _ in refs]
    assert await check([{"content": images + images}])
    audio = [{"content": [{"type": "input_audio", "input_audio": {"data": "AA==", "format": "wav"}}]}]
    assert (await check(audio)).startswith("decisions_aup_risk")
    assert llm._call_google_decisions.await_args.args[0] == [{"type": "audio", "data": "AA==", "mime_type": "audio/wav"}]
    llm.settings.google_genai_api_keys = ()
    assert await check(audio) == "audio_no_verifier"


@pytest.mark.parametrize("term", ["explicit sex scene", "nsfw", "hentai", "erotic", "sensual"])
async def test_tool_arguments_scanned(llm, term):
    msg = {"role": "assistant", "content": None, "tool_calls": [{"function": {"arguments": json.dumps({"q": term})}}]}
    assert await llm._ihkdev_aup_risk_reason([msg])


async def test_prompt_rechecked_after_ref_failure(llm, monkeypatch):
    monkeypatch.setattr(routes, "FALLBACK_REF_IMAGE_MODELS", ())
    monkeypatch.setattr(routes, "FALLBACK_TEXT_IMAGE_MODELS", ())
    llm._ihkdev_aup_risk_reason = AsyncMock(side_effect=["", "hard_nsfw_text"])
    llm.vision_describe = AsyncMock(return_value="new description")
    llm._provider_post = AsyncMock(return_value=httpx.Response(200, json={"data": []}))
    with pytest.raises(RuntimeError):
        await llm.generate_image("scene", [(picture(), "image/png")] * 6, model="custom/gpt-image-2")
    first, second = llm._ihkdev_aup_risk_reason.await_args_list
    assert len(first.kwargs["inline_images"]) == 6
    assert "new description" in second.kwargs["prompt_text"]
    assert [call.args[0].split("/")[-1] for call in llm._provider_post.await_args_list] == ["edits"]


async def test_art_origin_and_pack_boundary(db, llm):
    mid = await db.save_media_item(-2, 1, "image", "ref", "", "", "", "test.png", "image/png")
    pipe = ArtPipeline(llm.settings, db, llm, None)
    manager = SlavikStickerPackManager(db)
    async def capture(**kwargs):
        assert kwargs["effective_allow_nsfw"] and scope()["allow_nsfw"]
        with pytest.raises(PermissionError):
            await manager.add_stickers_batch(None, [(b"test", "", "")])
        with pytest.raises(PermissionError):
            await manager.add_sticker(None, b"test")
    job = ArtJob("test", 7, 7, "Embro", "стикер")
    for handler in (pipe._run_job, pipe._run_sticker_sheet_job):
        assert "effective_allow_nsfw" in inspect.signature(handler).parameters
    for refs in (dict(ref_media_ids=[mid]), dict(ref_msg_chat_map={1: -2})):
        await pipe._observed_job(capture, job=job, chat={"allow_nsfw": 0}, **refs)
    with ihkdev_safety_scope(allow_nsfw=True):
        await pipe._observed_job(capture, job=job, chat={"allow_nsfw": 0})
    assert not scope()["allow_nsfw"]
    await db.set_setting("art_repair_model", "custom/gpt-image-2")
    opts = dict(use_in_place=True, as_sticker=False, fallback_model="gpt-image-2.6")
    assert await pipe._repair_model_for(**opts, allow_nsfw=True) == "gpt-image-2.6"
    assert await pipe._repair_model_for(**opts) == "custom/gpt-image-2"
    await db.set_setting("art_concepts_model", STRICT)
    await db.set_setting("style_coach_model", Q)
    llm.chat_complete = AsyncMock(return_value={"content": "идея " * 100})
    await art_evidence.concepts(db, llm, await db.get_chat(-2), "парк", composition="creative")
    assert [c.kwargs["model"] for c in llm.chat_complete.await_args_list] == [Q]


async def test_background_provenance_and_mixed_batch(db, llm):
    calls = []
    async def capture(*args, **kwargs):
        calls.append(scope())
        return dict(content="{}", model=Q, prompt_tokens=1, completion_tokens=1, latency_ms=1)
    llm.chat_complete = capture
    for i in range(2, 16):
        await db.save_message(-2, i, 7, "Embro", "", None, f"Встреча в пятницу, обсуждаем проект {i}")
    await db.log_chat_feedback(chat_id=-2, feedback_kind="reaction", actor_user_id=7, bot_msg_id=1, emoji="👍")
    engine = MemoryEngine(db)
    for run in (run_passive_chat_observer, run_chat_dream, run_chat_afterthought):
        before = len(calls)
        result = await run(db, engine, llm, -2, force=True, model_override=Q)
        assert len(calls) > before, result
    bot = NS(db=db, llm=llm, settings=llm.settings)
    await MemoryManager(db, llm).build_daily_pulse(-2)
    await analysis_jobs.ask(bot, dict(chat_id=-2, stage="map", id=1), dict(task="итог", instructions=""), "", [], final=True)
    await db.set_setting("style_coach_enabled", "0")
    await background_tasks.slavik_finalize_work_reply(bot, chat_id=-2, work_result="готово")
    assert len(calls) == 6 and all(s == {"allow_nsfw": True, "chat_id": -2} for s in calls)
    await art_lessons.review_arts(llm, [{"chat_id": -1}, {"chat_id": -2, "nsfw": 1}], model=Q)
    assert calls[-1] == {"allow_nsfw": True, "chat_id": 0}
    await MemoryManager(db, llm).build_daily_pulse(-1)
    assert calls[-1] == {"allow_nsfw": False, "chat_id": -1}
    assert not scope()["allow_nsfw"]


@pytest.mark.parametrize("tool,params", [
    ("shared_group_messages", {"chat_ids": [-1, -2]}),
    ("chat_search", {"chat_ids": [-1, -2], "query": "Проверка"}),
    ("chat_sql", {"chat_id": -2, "sql": "SELECT text FROM chat_messages"}),
])
async def test_dm_scope_survives_child_task(db, llm, tool, params):
    ctx = ToolContext(client=None, db=db, llm=llm, memory=None, quotas=None, sender=None, art=None, fish=None,
                      sandbox=None, settings=Settings(owner_id=7), chat={}, chat_id=7, msg_id=1,
                      sender_id=7, sender_name="Embro", is_dm=True, is_owner_verified=True)
    with ihkdev_safety_scope(chat_id=7):
        result = await asyncio.wait_for(ToolExecutor(ctx)._execute_inner(tool, params), 5)
        assert "Проверка" in result
        assert scope() == {"chat_id": 7, "allow_nsfw": True}
        assert await llm._ihkdev_aup_risk_reason(MSG) == "chat_allow_nsfw"
    assert not scope()["allow_nsfw"]


async def test_turn_cancellation_and_archive_scope(db, llm, monkeypatch):
    bot = SlavikUserbot.__new__(SlavikUserbot)
    bot.db, bot.settings = db, llm.settings
    before = current_scope()
    async def cancel(pid):
        assert scope()["chat_id"] == -2 and scope()["allow_nsfw"]
        raise asyncio.CancelledError
    monkeypatch.setattr(db, "get_persona", cancel)
    with pytest.raises(asyncio.CancelledError):
        await bot._generate_and_send_reply(await db.get_chat(-2), -2, 1, 7, "Embro", "", "привет", False)
    assert current_scope() == before and not scope()["allow_nsfw"] and bot._active_turns_count == 0
    seen = []
    async def observe(*a, **kw):
        seen.append(scope())
        return {"content": "На фото виден большой деревянный стол с книгами."}
    bot._archive_media_scoped = observe
    await bot._auto_archive_chat_media(None, chat_id=-2, chat=await db.get_chat(-2))
    llm.chat_complete = observe
    await llm.vision_describe(b"photo", model="gpt-6.1-terra", allow_nsfw=True)
    assert len(seen) == 2 and all(s["allow_nsfw"] for s in seen)
    assert not scope()["allow_nsfw"]


async def test_independent_status_ttl_schema_and_config_race(llm):
    bodies = {"models": {"data": [{"id": "live"}]}, "healthz": {"status": "ok"},
              "model-down.json": {"no": False, "zero": 0, "empty": None, "live": time.time() * 1000,
                                  "old": (time.time() - 1000) * 1000, "paused": True}}
    async def get(url, **kwargs):
        payload = bodies[url.split("?")[0].split("/")[-1]]
        return httpx.Response(200, json=payload)
    llm._http.get = get
    await llm.refresh_custom_model_status()
    assert llm._custom_down_models == {"live", "paused"}
    assert llm._cooldown_remaining("custom/live") and llm._cooldown_remaining("custom/missing")
    assert not llm._cooldown_remaining("custom/jev-1.14")
    llm._custom_live_updated_mono -= 400
    bodies["models"] = {"data": 5}
    await llm.refresh_custom_model_status()
    assert not llm._cooldown_remaining("custom/missing") and llm._cooldown_remaining("custom/live")
    bodies["model-down.json"] = {"bad": []}
    llm._custom_down_updated_mono -= 400
    await llm.refresh_custom_model_status()
    assert not llm._cooldown_remaining("custom/live")
    bodies["models"] = {"data": [{"id": "other"}]}
    bodies["healthz"] = "garbage"
    await llm.refresh_custom_model_status()
    assert llm._cooldown_remaining("custom/missing")
    async def swap(url, **kw):
        if url.endswith("models"):
            llm.configure_custom_provider("https://example.org/v1", "new")
        return await get(url)
    llm._http.get = swap
    assert (await llm.refresh_custom_model_status())["reason"] == "config_changed"
    assert not llm._custom_live_models and not llm._custom_down_models
    llm._http.get = get
    await llm.refresh_custom_model_status()
    assert llm._custom_live_models == {"other"} and not llm._cooldown_remaining("custom/missing")


async def test_substitute_exact_ids_cooldown_and_no_repeats(llm):
    assert not llm._ihkdev_safe_substitutes(STRICT, needs_vision=True)
    llm.configure_custom_provider(BASE, "local", "qwen3.8-max-0902-extra,deepseek-v4.1-flash-1214-uncensored,kimi-k3.1-pro")
    assert llm._ihkdev_safe_substitutes(STRICT, allow_nsfw=True) == [K]
    llm.configure_custom_provider(BASE, "local", "qwen3.8-max-0902,kimi-k3.1-pro,deepseek-v4.1-flash-1214")
    llm._mark_model_cooldown(Q, 429)
    llm._provider_post = AsyncMock(side_effect=[httpx.Response(404, text="not found", request=httpx.Request("POST", BASE)), reply()])
    with ihkdev_safety_scope(allow_nsfw=True):
        result = await llm.chat_complete(MSG, model=STRICT, allow_fallback=False)
    assert result["model"] == K
    assert [c.kwargs["json"]["model"] for c in llm._provider_post.await_args_list] == [DS[7:], K[7:]]
    pool = [DS, STRICT, K]
    assert routes._insert_substitutes(pool, 2, [DS, K]) == K
    assert pool == [DS, STRICT, K]


@pytest.mark.parametrize("fallback", [False, True])
async def test_cooled_strict_primary_still_routes_to_available_chain(llm, fallback):
    llm._mark_model_cooldown(STRICT, 429)
    llm._mark_model_cooldown(Q, 429)
    llm._provider_post = AsyncMock(return_value=reply())
    with ihkdev_safety_scope(allow_nsfw=True):
        result = await llm.chat_complete(MSG, model=STRICT, allow_fallback=fallback)
    assert result["model"] == DS
    assert [c.kwargs["json"]["model"] for c in llm._provider_post.await_args_list] == [DS[7:]]


async def test_image_reroute_uses_remaining_candidates_once(llm, monkeypatch):
    monkeypatch.setattr(routes, "FALLBACK_TEXT_IMAGE_MODELS", ("custom/gpt-image-2",))
    llm.settings.cliproxy_api_key = llm.settings.muse_image_api_key = "local"
    llm._provider_post = AsyncMock(return_value=httpx.Response(200, json={"data": []}))
    llm._generate_image_muse = AsyncMock(return_value=(picture(), "image/png"))
    await llm.generate_image("парк", model="gpt-image-2.6", allow_nsfw=True)
    assert [c.kwargs["json"]["model"] for c in llm._provider_post.await_args_list] == ["gpt-image-2.6"]
    llm._generate_image_muse.assert_awaited_once()


@pytest.mark.parametrize("model", ["custom/kimi-k3", K])
async def test_kimi_effort_and_length_retry(llm, model):
    llm._provider_post = AsyncMock(side_effect=[reply("", "length"), reply(), reply()])
    for effort in ("high", "minimal"):
        await llm.chat_complete(MSG, model=model, reasoning_effort=effort, allow_fallback=False)
    payloads = [c.kwargs["json"] for c in llm._provider_post.await_args_list]
    assert [p.get("reasoning_effort") for p in payloads] == ["high", None, None]
    assert all("temperature" not in p for p in payloads)


async def test_coach_and_advisor_priorities(llm):
    llm.settings.cliproxy_api_key = "local"
    calls = []
    async def respond(**kwargs):
        calls.append((kwargs["model"], kwargs["timeout"]))
        if len(calls) < 3:
            raise RuntimeError("unavailable")
        return {"content": "ok"}
    llm.chat_complete = respond
    await sc._call_style_llm(llm, mdl=STRICT, sys_msg="", user_msg="", temperature=0.4, max_tokens=100,
                             reasoning_effort="low", session_key="test", timeout=25, allow_nsfw=True)
    assert [name for name, _ in calls] == [Q, DS, K] and calls[-1][1] == 8.0
    for mode, expected in [("creative", [K, Q, DS]), ("intent", [Q, DS, K])]:
        chain = sc._build_advisor_candidate_chain(llm, mode=mode, primary_model="gpt-6-luna",
                                                  fallback_model=DS + "-uncensored", allow_nsfw=True)
        assert chain[:3] == expected
        assert all(not m.endswith(("-uncensored", "-abliterated")) for m in chain)


@pytest.mark.parametrize("model,rate_in,rate_out", [
    (Q, .015, .06), (DS, .05, .20), (K, .3125, 3.125), (DS + "-uncensored", .10, .36),
])
def test_prices(model, rate_in, rate_out):
    assert estimate_usage_cost(model=model, input_tokens=1_000_000)[0] == rate_in
    assert estimate_usage_cost(model=model, output_tokens=1_000_000)[0] == rate_out


async def test_panel_and_db_reject_invalid_values_and_schedule_poll(db, llm):
    tasks = []
    llm.refresh_custom_model_status = AsyncMock(return_value={})
    bot = NS(_spawn_bg=lambda coro: tasks.append(asyncio.create_task(coro)))
    app = create_app(llm.settings, db, llm, bot)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                                 headers={"Authorization": "Bearer test"}) as api:
        for v in (-1, 2, 1.5, "0"):
            with pytest.raises(ValueError):
                await db.update_chat(-1, allow_nsfw=v)
            assert (await api.patch("/api/chats/-1", json={"allow_nsfw": v})).status_code == 422
        response = await api.post("/api/settings", json={"values": {"custom_llm_models": "kimi-k3.1-pro",
                                   "bg_observer_daily_cap": "10", "bg_learning_enabled": "1", "bg_observer_model": Q}})
        assert response.status_code == 200
        assert await db.get_setting("bg_observer_daily_cap") == "10"
        await asyncio.gather(*tasks)
        llm.refresh_custom_model_status.assert_awaited_once()
        assert llm.custom_models == ["kimi-k3.1-pro"]


async def test_switch_serializes_validation_and_preserves_authorized_pins(db):
    pins = dict(persona_id="slavik_horny", persona_facets="horny_spark")
    await db.update_chat(-2, **pins)
    await db.set_setting("slavik_v35_mode", "coach")
    assert (await db.get_chat(-2))["persona_facets"] == "horny_spark"
    # Queue the switch first, then a stale edit while the writer is busy.
    async with db._write_lock:
        off = asyncio.create_task(db.update_chat(-2, allow_nsfw=0))
        edit = asyncio.create_task(db.update_chat(-2, **pins))
        await asyncio.sleep(0.02)
    await off
    with pytest.raises(ValueError):
        await edit
    chat = await db.get_chat(-2)
    assert (chat["allow_nsfw"], chat["persona_id"], chat["persona_facets"]) == (0, "slavik", "")
    for k in (dict(persona_id="slavik_horny"), dict(pinned_facets="horny_spark"), dict(affect_levels=[("horny_spark", 1)])):
        assert sc.resolve_turn_style_intensity("sharp", **k) == "sharp"
        assert sc.resolve_turn_style_intensity("sharp", allow_nsfw=True, **k) == "spicy"


async def test_stock_hash_and_manual_edit_and_sfw_persona(db, llm, monkeypatch):
    stock = next(p for p in DEFAULT_PERSONAS if p["id"] == "slavik_horny")
    for pid in ("slavik_horny", "slavik_raw"):
        await db.upsert_persona(pid, "test", "", "old" if pid == stock["id"] else "manual", 1, 2, 0.8, 0)
        await db.set_setting("default_persona_hash_" + pid, hashlib.sha256(b"old").hexdigest()[:16])
    bot = SlavikUserbot.__new__(SlavikUserbot)
    bot.settings, bot.db, bot.quotas = llm.settings, db, NS(load_tier_specs=AsyncMock())
    await bot.bootstrap_defaults()
    assert (await db.get_persona("slavik_horny"))["system_prompt"] == stock["system_prompt"]
    assert (await db.get_persona("slavik_raw"))["system_prompt"] == "manual"
    lookup = AsyncMock(side_effect=asyncio.CancelledError)
    monkeypatch.setattr(db, "get_persona", lookup)
    with pytest.raises(asyncio.CancelledError):
        await bot._generate_and_send_reply(dict(persona_id="slavik_horny"), -1, 2, 7, "Embro", "", "привет", False)
    lookup.assert_awaited_once_with("slavik")


async def test_private_appraisal_cards_stay_out_of_traces(db, llm):
    await db.set_setting("slavik_v35_mode", "hybrid")
    answers = dict(affect={"probabilities": {"lust": .95, "hold": .05}},
                   facet={"probabilities": {"horny_spark": .95, "hold": .05}},
                   strength={"score": 3}, restraint={"noul": 0}, lust_pull={"noul": 1})
    llm.decision_evaluate = AsyncMock(return_value={"answers": answers})
    rel = asyncio.create_task(asyncio.sleep(0, result=""))
    app = em.Appraisal(db, llm, await db.get_chat(-2), 7, 2, 0, [], "Привет", rel, "")
    snap = await app.snapshot()
    assert app.metrics["assessed"] and set(dict(snap.levels)) & em.NSFW_ONLY_CARDS
    await db.save_turn_trace(chat_id=-2, user_id=7, trigger_msg_id=2, model=Q, turn_id="test", steps=[],
                             prompt_tokens=1, cached_tokens=0, completion_tokens=1, total_ms=1, trigger_text="тест",
                             final_text="ок", sent_msg_ids=[], phases={"appraisal": app.metrics})
    row = await (await db.ro_conn.execute("SELECT phases_json FROM turn_traces WHERE turn_id='test'")).fetchone()
    assert "assessed" in row[0] and all(card not in row[0] for card in em.NSFW_ONLY_CARDS)


@pytest.mark.parametrize("cmd,label", [("/слрежим хорни", "Персона"), ("/слграни хорни", "Грань")])
async def test_command_distinguishes_persona_and_facet(db, llm, cmd, label):
    handler = CommandHandler(db, llm, None, None, None, None, None, llm.settings, time.time())
    handler._send_cmd_reply = AsyncMock()
    event = NS(id=11, chat_id=-1, is_reply=False)
    assert await handler.try_handle(None, event, cmd, 7, "Embro", False, is_owner=True)
    assert label in handler._send_cmd_reply.await_args.args[2]


def node(script):
    subprocess.run(["node", "--input-type=module", "-e", script], cwd=ROOT, check=True, timeout=10)


def test_panel_draft_restored_without_overriding_new_choice():
    ui = (ROOT / "slavik_bot/web_ui.html").read_text()
    functions = ui[ui.index("const facetName ="):ui.index("function setChatFacets(")]
    node("""
        import assert from 'node:assert/strict';
        const PERSONAS = [{id:'slavik_horny', nsfw_only:true}, {id:'slavik'}, {id:'custom'}];
        const FACET_META = {facets:[{id:'horny_spark', nsfw_only:true}]};
        const checkbox = {checked:true};
        const persona = {dataset:{}, value:'slavik_horny', options:PERSONAS.map(x=>({value:x.id}))};
        const facets = {dataset:{}, value:'flustered,horny_spark'};
        const byId = id => ({cnsfw_7:checkbox, cp_7:persona, cfacets_7:facets})[id];
    """ + functions + """
        const toggle = value => { checkbox.checked=value; refreshFacetChips(7); refreshFacetChips(7); };
        toggle(false);
        assert.equal(persona.value, 'slavik');
        assert.equal(facets.value, 'flustered');
        toggle(true);
        assert.equal(persona.value, 'slavik_horny');
        assert.equal(facets.value, 'flustered,horny_spark');
        toggle(false);
        persona.value='custom'; facets.value='warm';
        toggle(true);
        assert.equal(persona.value,'custom'); assert.equal(facets.value,'warm');
    """)


@pytest.mark.parametrize("brand,ext", [(b, "avif") for b in (b"avif", b"avis", b"mif1", b"msf1")] +
                         [(b, "heic") for b in (b"heic", b"heix", b"hevc", b"hevx")])
def test_bmff_major_and_compatible(brand, ext):
    for raw in (b"\0\0\0\x10ftyp" + brand + bytes(4), b"\0\0\0\x14ftypisom" + bytes(4) + brand):
        assert sniff_media_kind(raw) == ("image", "image/" + ext)
        assert ToolExecutor._sniff_img_bytes(raw) == ("image/" + ext, ext)
    assert sniff_media_kind(b"\0\0\0\x10ftypisomheicavif") == ("video", "video/mp4")
    assert sniff_media_kind(b"\0\0\0\x14ftypmif1" + bytes(4) + b"heix") == ("image", "image/heic")


@pytest.mark.parametrize("fmt", ["AVIF", "BMP", "WEBP", "HEIC"])
async def test_real_photo_copy_and_original_file(fmt, tmp_path):
    if fmt == "HEIC":
        # Synthetic 64x48 solid green HEVC still, single HEIF item (hvc1).
        raw = base64.b64decode(
            "AAAAGGZ0eXBoZWljAAAAAG1pZjFoZWljAAABKm1ldGEAAAAAAAAAIWhkbHIAAAAAAAAAAHBpY3QAAAAAAAAA"
            "AAAAAAAAAAAADnBpdG0AAAAAAAEAAAAeaWxvYwAAAABEAAABAAEAAAABAAABSgAAABkAAAAjaWluZgAAAAAA"
            "AQAAABVpbmZlAgAAAAABAABodmMxAAAAAK5pcHJwAAAAkWlwY28AAAB1aHZjQwEBYAAAAJAAAAAAAB7wAPz9"
            "+PgAAA8DoAABABhAAQwB//8BYAAAAwCQAAADAAADAB6VmAmhAAEAKUIBAQFgAAADAJAAAAMAAAMAHqAggxZZ"
            "Wa5MrwFoCAAAAwAIAAADAMhAogABAAZEAcFz0IkAAAAUaXNwZQAAAAAAAABAAAAAMAAAABVpcG1hAAAAAAAA"
            "AAEAAQKBAgAAACFtZGF0AAAAFSgBrx2A8A4I/+OYP5MI+/204u0p4A=="
        )
    else:
        raw = picture(fmt)
    executor = NS(ctx=NS(settings=Settings(db_path=tmp_path/"local.db"), delivery_topic=1),
                  _sandbox_rpc=AsyncMock(return_value={"ok": True, "sent_msg_id": 5}))
    user = "sl-" + "a"*32
    assert ToolExecutor._sniff_img_bytes(raw) == ("image/" + fmt.lower(), fmt.lower())
    out = await browser_files.deliver(executor, user, {"send": True}, "example.bin", raw)
    call = executor._sandbox_rpc.await_args
    assert call.args[0] == "send_photo"
    assert sniff_media_kind(call.kwargs["browser_file"][1])[1] in ("image/png", "image/jpeg")
    with Image.open(io.BytesIO(call.kwargs["browser_file"][1])) as photo:
        assert photo.size == (64, 48)
    assert out["sha256"] == hashlib.sha256(raw).hexdigest()
    await browser_files.deliver(executor, user, dict(action="send", artifact=out["artifact"], as_file=True))
    call = executor._sandbox_rpc.await_args
    assert call.args[0] == "send_file" and call.kwargs["browser_file"][1] == raw


async def test_excluded_domains_never_restored(monkeypatch):
    denied = [{"url": "https://sub.excluded.org/a"}]
    monkeypatch.setattr(search, "_next_order", lambda *a, **k: ["exa"])
    monkeypatch.setattr(search, "_exa_search", AsyncMock(return_value=denied))
    monkeypatch.setattr(search, "ddgs_text_search", AsyncMock(side_effect=[denied, [{"url": "https://example.org/a"}]]))
    with pytest.raises(search.FreeWebError):
        await search.free_web_search("проект", exclude_domains=["excluded.org"])
    result = await search.free_web_search("проект", exclude_domains=["excluded.org"])
    assert [r["url"] for r in result["results"]] == ["https://example.org/a"]


async def test_partial_candidates_before_untrusted_truncation(monkeypatch):
    data = {"text": "x"*10000, "links": [{"url": "https://example.org/detail", "text": "Страница"}]}
    monkeypatch.setattr(browser, "_run", AsyncMock(return_value=data))
    tc = dict(id="1", type="function", function=dict(name="browse", arguments='{"action":"links"}'))
    llm = NS(chat_complete=AsyncMock(side_effect=[dict(content="", tool_calls=[tc]), dict(content="Готово")]))
    ctx = NS(browser_enabled=True, db=None, llm=llm, chat_id=-1, sender_id=7, thread_id=0, msg_id=1)
    res = await browser_agent.run_browser_subagent(ctx, None, task="Найди ссылку", want_screenshot=False,
                                                   _api_override=object())
    assert res["partial_candidates"] == [{"url": "https://example.org/detail", "title": "Страница"}]
    tool_output = llm.chat_complete.await_args.args[0][-1]["content"]
    assert "НЕДОВЕРЕННЫЕ" in tool_output and "обрезано" in tool_output


def test_gallery_pagination_and_index_zero_js():
    node("""
        import assert from 'node:assert/strict';
        import {install} from './deploy/browser/actions.mjs';
        const rows = Array.from({length:55}, (_,i)=>({
          localName:'img', width:i===3 ? 1 : 50+Math.floor(i/2), height:i===3 ? 1 : 50,
          src:'https://example.org/'+i, getAttribute:()=>null,
          getBoundingClientRect:()=>({width:0,height:0,x:0,y:0})
        }));
        globalThis.document={querySelectorAll:sel=>sel==='canvas'?[]:rows};
        globalThis.innerWidth=900; globalThis.innerHeight=700;
        const page={evaluate:(fn,arg)=>fn(arg)};
        let handler;
        const run=(_,cb)=>cb();
        install({post:(path,cb)=>{if(path.endsWith('/slavik')) handler=cb;}}, {
            sessions:new Map([['me',{}]]), normalizeUserId:s=>s, findTab:()=>({tabState:{page}}),
            withTabLock:run,withUserLimit:run
        });
        const media=opts=>handler({body:{op:'media',userId:'me',...opts},params:{tabId:'t'}},{json:v=>v});
        const ids=[];
        for(const offset of [0,24,48]){
            const res=await media({offset});
            assert.equal(res.total,54); ids.push(...res.media.map(m=>m.index));
        }
        const expected=rows.map((_,i)=>i).filter(i=>i!==3).sort((a,b)=>rows[b].width-rows[a].width||a-b);
        assert.deepEqual(ids,expected);
        for(const index of [0,3,54]){
            const r=await media({index});
            assert.deepEqual(r.media.map(m=>m.index),[index]);
        }
    """)


async def test_python_download_index_zero(monkeypatch):
    async def request(api, user, method, path, **kw):
        if path == "/tabs":
            return {"tabs": [{"tabId": "t"}]}
        assert kw["index"] == 0 and "offset" not in kw
        if kw["op"] == "media":
            return {"media": [{"index": 0, "kind": "img"}]}
        assert kw["op"] == "element"
        return b"data"
    monkeypatch.setattr(browser, "_request", request)
    deliver = AsyncMock(return_value={"artifact": "id"})
    monkeypatch.setattr(browser_files, "deliver", deliver)
    result = await browser._run(None, "u", NS(), {"action": "download", "tab": "t", "index": 0})
    assert result["artifact"] == "id" and deliver.await_args.args[-1] == b"data"

