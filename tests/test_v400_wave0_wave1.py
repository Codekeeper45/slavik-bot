"""v40.0 Waves 0–1. Real SQLite, workspace, Pillow, executor and HTTP serialization.
External services are isolated behind ShadowTelegramClient, MockTransport and test doubles.
"""
import asyncio
import base64
import io
import json
from dataclasses import FrozenInstanceError
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from PIL import Image

from slavik_bot import flight, visual_fragments
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.dm_bridge import is_native_vision_enabled
from slavik_bot.harness import begin_call_scratch, end_call_scratch
from slavik_bot.llm import LLMClient, TERRA, choose_adaptive_reasoning_effort, strip_inline_images
from slavik_bot.memory_engine import MemoryEngine
from slavik_bot.multimodal_turn import (
    MultimodalTurn, ObservationStore, drain_visual_observations, text_chars,
)
from slavik_bot.quotas import QuotaManager
from slavik_bot.sandbox_repl import SandboxManager, scope_for
from slavik_bot.sandbox_worker import SlavikSandboxAPI
from slavik_bot.shadow_bench.mocks import ShadowOutbox, ShadowTelegramClient
from slavik_bot.tg_client import SlavikUserbot
from slavik_bot.tool_domains import browser, chat_info
from slavik_bot.tools import TOOL_SCHEMAS, ToolContext, ToolExecutor

CID = -1002040040


def png(color="red", size=(100, 80)):
    out = io.BytesIO()
    Image.new("RGB", size, color).save(out, "PNG")
    return out.getvalue()


@pytest.fixture
async def ex(tmp_path):
    db = Database(tmp_path / "shadow.db")
    await db.connect()
    try:
        await db.upsert_chat(CID, "Shadow", "", "supergroup")
        settings = Settings(db_path=db.path, owner_id=1, cache_dir=tmp_path / "cache", google_genai_api_keys=())
        sandbox = SandboxManager(tmp_path / "data", tmp_path / "worker.py")
        ctx = ToolContext(
            db=db, settings=settings, client=None, memory=None, sandbox=sandbox, fish=None, sender=None,
            llm=SimpleNamespace(vision_describe=AsyncMock(return_value="Описание")),
            art=SimpleNamespace(), quotas=QuotaManager(db, owner_id=1), chat_id=CID, msg_id=30,
            sender_id=1, sender_name="Embro", chat=await db.get_chat(CID),
            observation_store=ObservationStore(), native_vision_active=True,
        )
        ws = sandbox.workspace_for(scope_for(ctx), is_owner=ctx.is_owner)
        (ws / "a.png").write_bytes(png())
        (ws / "b.png").write_bytes(png("blue"))
        yield ToolExecutor(ctx)
        ctx.observation_store.close()
    finally:
        await db.close()


def test_contracts_and_defaults():
    tools = {t["function"]["name"]: t["function"]["parameters"]["properties"] for t in TOOL_SCHEMAS}
    assert len(tools) == len(TOOL_SCHEMAS) == 56
    assert len(json.dumps(TOOL_SCHEMAS, ensure_ascii=False)) < 30_850
    assert {"like_ref", "crop"} <= tools["find_chat_references"].keys()
    for name in ("chat_inspect_image", "web_inspect_image"):
        assert set(tools[name]["view"]["enum"]) == {"auto", "pixels", "describe", "both"}
    for text in ("ок", "архитектура", "вопрос?\n" * 100):
        assert choose_adaptive_reasoning_effort("auto", text, default_effort="high") == "high"
        assert choose_adaptive_reasoning_effort("low", text, step=5) == "low"
    assert is_native_vision_enabled({})
    assert not is_native_vision_enabled({"allow_nsfw": 1})
    assert is_native_vision_enabled({"allow_nsfw": 1, "native_vision": 1})


async def test_quota_target_and_private_chat_note(ex):
    c = ex.ctx
    for uid in (11, 12):
        await c.db.save_message(CID, uid, uid, "Игорь", f"nick{uid}", None, "текст")
    real = c.quotas.format_user_status_plain
    c.quotas.format_user_status_plain = AsyncMock(wraps=real)
    for target, error in (("@nonexistent_user", "unresolved"), ("Игорь", "ambiguous"), ("replied", "unresolved"), (0, "unresolved")):
        outcome = await ex.execute_outcome("check_my_quota", {"target_user": target})
        assert not outcome.ok and error in outcome.display_out
    c.quotas.format_user_status_plain.assert_not_awaited()
    await ex._do_check_my_quota("свой")
    assert c.quotas.format_user_status_plain.await_args.args == (CID, 1)
    await ex._do_check_my_quota("@nick11")
    assert c.quotas.format_user_status_plain.await_args.args == (CID, 11)
    await c.db.update_chat(CID, custom_note="private-marker")
    assert "private-marker" not in await ex.execute("chat_info", {"action": "info"})
    c.is_dm = True
    c.chat_id = 1
    assert "private-marker" in await chat_info._exec_chat_summary(ex, CID, None)
    c.is_owner_verified = False
    assert "private-marker" not in await chat_info._exec_chat_summary(ex, CID, None)


async def test_shadow_trigger_reply_no_future_or_sends(ex, tmp_path):
    c = ex.ctx
    for n in (29, 30, 31):
        await c.db.save_message(CID, n, 2, "A", "a", None, "", media_type="фото")
    rows = await c.db.get_recent_messages(CID, limit=5)
    bot = object.__new__(SlavikUserbot)
    outbox = ShadowOutbox(tmp_path)
    bot.client = ShadowTelegramClient(db_path=c.db.path, outbox=outbox,
                                      media_fixture_map={n: str(ex._ws_root() / "a.png") for n in (29, 30, 31)})
    bot._historical_shadow = True
    prepare = bot._prepare_turn_inline_images
    assert await prepare(CID, 30, 29, rows, None) == []
    bot._shadow_visual_client_read = True
    images = await prepare(CID, 30, 29, rows, None)
    assert [i["msg_id"] for i in images] == [30, 29]
    assert Image.open(io.BytesIO(base64.b64decode(images[0]["b64"]))).format == "JPEG"
    bot._shadow_visual_provider = AsyncMock(return_value=png())
    assert len(await prepare(CID, 30, 31, rows, None)) == 1
    bot._shadow_visual_provider.assert_awaited_once_with(CID, 30)
    bot._historical_shadow = False
    bot._shadow_visual_provider = bot.client = None
    bot._shadow_visual_bytes = {(CID, 29): png(), (CID, 31): png()}
    assert [i["msg_id"] for i in await prepare(CID, 30, 29, rows, None, shadow=True)] == [29]
    assert not any(outbox.to_dict().values())


def test_store_bounds_crop_versions_pins_and_reopen():
    store = ObservationStore()
    data = png(size=(2400, 1200))
    first = store.register(data, "ws:a")
    assert (first.observation_id, first.width, first.height) == ("img#1", 1280, 640)
    with pytest.raises(FrozenInstanceError):
        first.label = "edited"
    assert store.register(data, "ws:a") == first
    crop = store.register(data, "ws:a", crop=[0, 0, .8, 1], pinned=True)
    assert crop.width == 1600 and crop.observation_id == "img#2"
    assert store.register(png("black"), "ws:a").observation_id == "img#3"
    store.evict_old_rounds(4)
    assert store.get("img#1").evicted and not store.get("img#2").evicted
    assert store.reopen("img#1", round_index=5).sha256 == first.sha256
    assert store.materialize_data_url("img#1").startswith("data:image/png;base64,")
    store.close()
    assert store.byte_size == 0 and not store.get("img#1")
    with pytest.raises(ValueError):
        store.read("img#1")
    tiny = ObservationStore(max_bytes=first.byte_size)
    tiny.register(data, "ws:a", pinned=True)
    with pytest.raises(ValueError):
        tiny.register(data, "ws:b")
    assert tiny.byte_size == first.byte_size


async def test_parallel_capture_cache_and_reopen(ex):
    async def look(name):
        return await ex.execute_outcome("chat_inspect_image", {"file_path": name + ".png"}, call_id=name)

    a, b = await asyncio.gather(look("a"), look("b"))
    for call in (a, b):
        assert call.ok and len(call.observations) == 1, call.display_out
        frame = call.observations[0]
        assert frame.call_id == call.call_id and frame.source_ref == f"ws:{call.call_id}.png"
    store = ex.ctx.observation_store
    store.evict_old_rounds(3)
    ex.ctx.round_index = 4
    (ex._ws_root() / "a.png").unlink()
    cached = await ex.execute_outcome("chat_inspect_image", {"file_path": "a.png"}, call_id="hit")
    assert cached.observations[0].observation_id == a.observations[0].observation_id
    assert cached.observations[0].call_id == "hit" and cached.observations[0].round_index == 4
    ref = b.observations[0].observation_id
    assert store.get(ref).evicted
    again = await ex.execute_outcome("web_inspect_image", {"artifact": ref, "view": "pixels"}, call_id="again")
    assert again.observations[0].observation_id == ref and not store.get(ref).evicted
    ex.ctx.llm.vision_describe.assert_not_awaited()


@pytest.mark.parametrize("view,frames,descriptions", [("auto", 1, 0), ("both", 1, 1), ("describe", 0, 1), ("pixels", 1, 0)])
async def test_inspection_modes(ex, view, frames, descriptions):
    ex._fetch_and_verify_web_image = AsyncMock(return_value=(png(), "image/png", "png", {"safe": True}))
    for name, options in (
        ("chat_inspect_image", dict(file_path="a.png", crop=[0, 0, .5, 1])),
        ("web_inspect_image", dict(url="https://example.org/image.png")),
        ("web_inspect_image", dict(urls=["https://example.org/a", "https://example.org/b"])),
    ):
        result = await ex.execute_outcome(name, dict(options, view=view), call_id="check")
        assert result.ok and len(result.observations) == frames, result.display_out
        assert ex.ctx.llm.vision_describe.await_count == descriptions
        ex.ctx.llm.vision_describe.reset_mock()
    ex.ctx.native_vision_active = False
    text = await ex.execute_outcome("chat_inspect_image", {"file_path": "b.png"})
    assert not text.observations and "Описание" in text.display_out
    ex.ctx.native_vision_active = True
    pixels = await ex.execute_outcome("chat_inspect_image", {"file_path": "b.png"})
    assert pixels.observations and "Описание" not in pixels.display_out


def test_hysteresis_last_round_after_user_message_and_pin():
    store = ObservationStore()
    turn = MultimodalTurn(store)
    messages = [dict(role="user", content=[{"type": "image_url", "image_url": {"url": "X"*400_000}}])]
    results, handles = {}, {}
    for n in range(14):
        cid = str(n)
        frame = store.register(png(), f"msg:#{n}", round_index=n, pinned=n == 0)
        turn.add_tool(cid, n, [frame])
        messages.append(dict(role="tool", tool_call_id=cid, content="t"*18_000))
    assert not turn.compact(messages, handles, results)
    assert not store.get("img#2").evicted
    for i in range(12):
        turn.add_tool(f"batch{i}", 13)
        messages.append(dict(role="tool", tool_call_id=f"batch{i}", content="z"*900))
    messages.append(dict(role="user", content="[Кадры инструментов]"))
    assert turn.compact(messages, handles, results)
    assert text_chars(messages) <= 150_000
    assert all(m["content"] == "z"*900 for m in messages[-13:-1])
    assert len(messages[-14]["content"]) == 18_000
    assert results["res#1"] == "t"*18_000
    assert all(store.get(f"img#{n}").evicted for n in range(2, 13))
    assert all(not store.get(f"img#{n}").evicted for n in (1, 13, 14))
    parts = turn.responses_input(messages, TERRA)[2]["output"]
    assert json.loads(parts[-1]["text"])["evicted"] is True
    assert not turn.compact(messages, handles, results)
    assert json.dumps(turn.chat_messages(messages)).count("data:image/") == 3


def test_fifty_round_prompt_prefix_stability():
    turn = MultimodalTurn(ObservationStore())
    messages, handles, results = [], {}, {}
    cuts = 0
    for step in range(50):
        turn.add_tool(str(step), step)
        messages.append({"role": "tool", "tool_call_id": str(step), "content": "i"*9500})
        before = json.dumps(messages)
        if turn.compact(messages, handles, results):
            cuts += 1
            assert text_chars(messages) <= 150000
        else:
            assert before == json.dumps(messages)
    assert 1 <= cuts <= 3


@pytest.fixture
async def llm(tmp_path):
    client = LLMClient(Settings(db_path=tmp_path / "llm.db", cliproxy_base_url="http://localhost:8317/v1"))
    try:
        yield client
    finally:
        await client.close()


def assistant_call(cid, name="chat_inspect_image"):
    return {"role": "assistant", "content": "", "tool_calls": [
        {"id": cid, "type": "function", "function": {"name": name, "arguments": "{}"}}
    ]}


def with_frame(turn, messages, cid, n, color="red"):
    messages.append(assistant_call(cid))
    messages.append(dict(role="tool", tool_call_id=cid, content="ok"))
    frame = turn.store.register(png(color), f"msg:#{n}", call_id=cid, round_index=n)
    turn.add_tool(cid, n, [frame])
    return frame


async def test_responses_replay_surgical_cache_retry_and_recording(llm, ex):
    import zlib
    from slavik_bot.telemetry import telemetry_scope

    requests = []
    raw_items = [
        dict(type="reasoning", id="rs", encrypted_content="OPAQUE-SENTINEL", summary=[]),
        dict(type="function_call", call_id="act", id="fc_1", name="chat_inspect_image", arguments='{"file_path":"a.png"}'),
    ]

    def handler(req):
        assert req.url.path == "/v1/responses"
        payload = json.loads(req.content)
        requests.append(payload)
        if len(requests) == 1:
            return httpx.Response(400, json={"error": {"param": "prompt_cache_key", "message": "unsupported"}})
        output = raw_items if len(requests) == 2 else [
            {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Красный"}]}
        ]
        return httpx.Response(200, json=dict(output=output, usage=dict(input_tokens=110,
            input_tokens_details={"cached_tokens": 77}, output_tokens=15, output_tokens_details={"reasoning_tokens": 8})))

    await llm._http.aclose()
    llm._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    turn = MultimodalTurn(ex.ctx.observation_store)
    messages = [{"role": "system", "content": "system"}, {"role": "user", "content": "Что на картинке?"}]
    kw = dict(model=TERRA, tools=TOOL_SCHEMAS, session_key="chat_44",
              reasoning_effort="medium", use_responses=True, multimodal_turn=turn, allow_fallback=False)
    with telemetry_scope(chat_id=CID, msg_id=30, turn_id="v40-test"), flight.bind(ex.ctx.db):
        first = await llm.chat_complete(messages, **kw)
        assert requests[0].pop("prompt_cache_key").startswith("ses_slavik_")
        assert requests[0] == requests[1]
        assert requests[1]["store"] is False and requests[1]["reasoning"] == {"effort": "medium"}
        assert requests[1]["include"] == ["reasoning.encrypted_content"]
        assert len(requests[1]["tools"]) == 56 and all(t["strict"] is False for t in requests[1]["tools"])
        assert first["raw_output_items"] == raw_items and first["tool_calls"][0]["id"] == "act"
        assert "OPAQUE" not in str(first["raw_message"])
        assert first["cached_tokens"] == 77 and first["reasoning_tokens"] == 8
        turn.add_output(first)
        messages.append(first["raw_message"])
        tool = await ex.execute_outcome("chat_inspect_image", {"file_path": "a.png"}, call_id="act")
        turn.add_tool("act", 0, tool.observations)
        messages.append(dict(role="tool", content=tool.display_out, tool_call_id="act"))
        second = await llm.chat_complete(messages, **kw)
        assert second["content"] == "Красный"
        assert "prompt_cache_key" not in requests[-1]
        assert requests[-1]["input"][:len(requests[1]["input"])] == requests[1]["input"]
        replay = requests[-1]["input"]
        assert replay[-3:-1] == raw_items
        assert replay[-1]["call_id"] == "act" and replay[-1]["type"] == "function_call_output"
        parts = replay[-1]["output"]
        assert [p["type"] for p in parts] == ["input_text", "input_image"]
        assert "img#1" in parts[0]["text"]
        assert parts[-1]["type"] == "input_image" and parts[-1]["image_url"].startswith("data:image/")
    await ex.ctx.db.flight.flush()
    rows = await (await ex.ctx.db.conn.execute("SELECT data FROM trace_blobs")).fetchall()
    assert rows
    stored = b"".join(zlib.decompress(row[0]) for row in rows)
    assert b"OPAQUE" not in stored and b"base64," not in stored and b"encrypted_content" not in stored
    turn.close()
    assert not turn.raw


@pytest.mark.parametrize("code", [404, 405, 501, None])
async def test_chat_fallback_post_round_and_tool_order(llm, code):
    turn = MultimodalTurn(ObservationStore())
    msgs = [dict(role="user", content="test")]
    with_frame(turn, msgs, "a", 0)
    msgs[1]["tool_calls"].extend(assistant_call("b")["tool_calls"])
    b = turn.store.register(png("blue"), "ws:b", call_id="b")
    turn.add_tool("b", 0, [b])
    msgs.append(dict(role="tool", tool_call_id="b", content="ok"))
    seen = []

    async def post(url, *, json, **kw):
        seen.append(url)
        if url.endswith("/responses"):
            return httpx.Response(code)
        wire = json["messages"]
        assert [m["role"] for m in wire[-4:]] == ["assistant", "tool", "tool", "user"]
        assert len([p for p in wire[-1]["content"] if p["type"] == "image_url"]) == 2
        assert strip_inline_images(wire)[-1]["content"].startswith("[Кадры инструментов]")
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    llm._provider_post = post
    result = await llm.chat_complete(msgs, model=TERRA if code else "gpt-5", session_key="chat_test",
                                     use_responses=True, multimodal_turn=turn, allow_fallback=False)
    assert result["content"] == "ok" and len(seen) == (2 if code else 1)
    assert seen[-1].endswith("/chat/completions")
    assert turn.responses_disabled == bool(code)


@pytest.mark.parametrize("responses", [True, False])
async def test_image_rejection_is_partial_and_stays_partial(llm, responses):
    turn = MultimodalTurn(ObservationStore())
    msgs = [dict(role="user", content="test")]
    old = with_frame(turn, msgs, "old", 0)
    fresh = with_frame(turn, msgs, "new", 1, "blue")
    bad = turn.store.register(png("black"), "ws:bad", call_id="new", round_index=1)
    turn.add_tool("new", 1, (fresh, bad))
    seen = []

    async def post(url, *, json, **kw):
        seen.append(json)
        if len(seen) == 1:
            return httpx.Response(400, text="invalid image input[4].output[4]" if responses else "bad image")
        if responses:
            return httpx.Response(200, json={"output": [{"type": "message", "content": [{"type": "output_text", "text": "ok"}]}]})
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    llm._provider_post = post
    for _ in range(2):
        await llm.chat_complete(msgs, model=TERRA, use_responses=responses, multimodal_turn=turn, allow_fallback=False)
    assert len(seen) == 3 and seen[1] == seen[2]
    for body in seen[1:]:
        body = json.dumps(body)
        assert "HTTP 400" in body and "img#3" in body
        assert turn.store.materialize_data_url(bad.observation_id) not in body
        for kept in (old, fresh):
            assert turn.store.materialize_data_url(kept.observation_id) in body


async def test_strict_gate_all_sixteen_sequential_cached_and_fail_closed(llm):
    llm.has_google_decisions = lambda *_: True
    batches = []
    busy = False
    risk = False

    async def verify(state, *_, **kw):
        nonlocal busy
        assert not busy and kw["redact_telemetry"]
        busy = True
        await asyncio.sleep(0)
        batches.append([base64.b64decode(x["data"]) for x in state if x["type"] == "image"])
        busy = False
        if risk:
            raise TimeoutError()
        return {"answers": {"ihkdev_aup_risk": {"noul": .03}}}

    llm._call_google_decisions = verify
    images = [(png((i, 20, 20)), "image/png") for i in range(16)]
    for _ in range(2):
        assert not await llm._ihkdev_aup_risk_reason([], inline_images=images)
    assert [len(b) for b in batches] == [5, 5, 5, 1]
    assert sum(batches, []) == [image for image, _ in images]
    risk = True
    images[-1] = (png("orange"), "image/png")
    assert "fail_closed" in await llm._ihkdev_aup_risk_reason([], inline_images=images)
    assert len(batches) == 5 and batches[-1] == [images[-1][0]]
    risk = False
    assert not await llm._ihkdev_aup_risk_reason([], inline_images=images)
    llm._aup_gate_cache.clear()
    parts = [{"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(raw).decode()}}
             for raw, _ in images]
    assert not await llm._ihkdev_aup_risk_reason([dict(role="user", content=parts)])
    assert [len(b) for b in batches[-4:]] == [5, 5, 5, 1]


async def test_sandbox_rpc_scope_preview_and_art(ex, monkeypatch):
    ex.ctx.art.generate_sync = AsyncMock(return_value=(png(), "image/png"))
    api = SlavikSandboxAPI()
    monkeypatch.setattr(api, "_workspace_dir", ex._ws_root)
    loop = asyncio.get_running_loop()

    def rpc(method, **params):
        return asyncio.run_coroutine_threadsafe(ex._sandbox_rpc(method, params), loop).result(timeout=5)

    monkeypatch.setattr(api, "_rpc_invoke", rpc)
    _, token = begin_call_scratch("py", 5)
    try:
        a = await asyncio.to_thread(api.look, "a.png", crop=[0, 0, .5, 1], label="left", pin=True)
        assert a["ref"] == "img#1" and a["pinned"]
        assert (await asyncio.to_thread(api.observe, "b.png"))["ref"] == "img#2"
        preview = await asyncio.to_thread(api.render_preview, "a.png", observe=True)
        assert preview["observation"]["ref"] == "img#3"
        art = await asyncio.to_thread(api.generate_art_to_file, "пейзаж", observe=True)
        assert art["ok"] and art["observation"]["ref"] == "img#4"
        frames = drain_visual_observations()
        assert len(frames) == 4 and all(f.call_id == "py" and f.round_index == 5 for f in frames)
        with pytest.raises(ValueError):
            await ex._sandbox_rpc("look", {"path": "../outside.png"})
    finally:
        end_call_scratch(token)


@pytest.mark.parametrize("action", ["screenshot", "vision"])
async def test_camofox_som_frame(ex, monkeypatch, tmp_path, action):
    ex.ctx.browser_enabled = True
    key = tmp_path / "access"
    key.write_text("CAMOFOX_ACCESS_KEY=mock")
    monkeypatch.setattr(browser, "ACCESS", key)
    monkeypatch.setattr(browser, "BASE", "http://127.0.0.1:9381")

    def serve(req):
        if req.url.path == "/tabs":
            return httpx.Response(200, json={"tabs": [{"tabId": "t", "url": "https://example.org/"}]})
        assert json.loads(req.content)["annotate"] is True
        meta = base64.b64encode(json.dumps({"marks": [{"mark": 1, "center": [21, 22]}]}).encode()).decode()
        return httpx.Response(200, content=png(), headers={"X-Slavik-Meta": meta})

    client = httpx.AsyncClient
    monkeypatch.setattr(browser.httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(serve), **kw))
    result = await ex.execute_outcome("browser", {"action": action, "tab": "t", "annotate": True}, call_id="screen")
    assert result.ok and "marks" in result.display_out and "img#1" in result.display_out, result.display_out
    assert result.observations[0].source_ref == "browser:t"
    ex.ctx.llm.vision_describe.assert_not_awaited()
    described = await ex.execute_outcome("browser", {"action": action, "tab": "t", "annotate": True, "view": "describe"})
    assert "Описание" in described.display_out and not described.observations


async def test_reverse_strip_uses_verified_top_hits(ex, monkeypatch):
    hits = [dict(url=f"https://example.org/{i}") for i in range(7)]
    search = AsyncMock(return_value=dict(images=hits, ok=True))
    monkeypatch.setattr("slavik_bot.reverse_image_search.reverse_search_image", search)
    ex._fetch_and_verify_web_image = AsyncMock(side_effect=[
        (png("blue"),), PermissionError(), (png("yellow"),), (png("orange"),)
    ])
    result = await ex.execute_outcome("reverse_image_search", {"file_path": "a.png", "crop": [0, 0, .5, 1]}, call_id="rev")
    assert result.ok and "img#1" in result.display_out, result.display_out
    assert result.observations[0].label == "Query | 1 | 3 | 4"
    assert ex._fetch_and_verify_web_image.await_count == 4
    assert Image.open(io.BytesIO(search.await_args.args[0])).size == (50, 80)


async def test_fragment_lookup_and_text_search_sheets(ex, monkeypatch):
    db = ex.ctx.db
    await MemoryEngine(db).ensure_schema()
    images = {1: png("red"), 2: png("blue")}
    monkeypatch.setattr(visual_fragments, "load_source", AsyncMock(side_effect=lambda c, mid: images[mid]))
    for mid, data in images.items():
        await db.save_message(CID, mid, 7, "Author", "author", None, "", media_type="photo")
        box, desc = visual_fragments.fingerprints(data, [[0, 0, 1000, 1000]])[0]
        await db.conn.execute("""INSERT INTO visual_sightings
            (chat_id,msg_id,slug,name,source_user,source_kind,appearance,evidence,changed_at)
            VALUES(?,?,'match','figure',7,'msg','color','image',1)""", (CID, mid))
        await db.conn.execute("INSERT INTO visual_fragments VALUES(?,?,'match',?,?)", (CID, mid, box, desc))
    await db.conn.commit()
    mixed = Image.new("RGB", (100, 100), "red")
    mixed.paste("blue", (50, 0, 100, 100))
    mixed.save(ex._ws_root() / "pair.png")
    for x, expected in ((0, 1), (.5, 2)):
        result = await ex.execute_outcome("find_chat_references", {"like_ref": "ws:pair.png", "crop": [x, 0, .5, 1]})
        assert result.ok and result.observations, result.display_out
        assert f"Query | 1 msg:#{expected}" in result.observations[0].label
    ex.ctx.art.find_chat_visual_refs = AsyncMock(return_value=[dict(source="chat", msg_id=2, prob=.8, label="blue")])
    result = await ex.execute_outcome("find_chat_references", {"query": "картинка"})
    assert result.ok and "1 msg:#2" in result.observations[0].label, result.display_out


async def test_shadow_branch_live_loop_with_local_images_and_mock_terra(ex, tmp_path, monkeypatch):
    """Exercise the real tg_client loop, time rewind, HTTP conversion and Shadow outbox."""
    from slavik_bot.shadow_bench.branch import create_shadow_branch
    from slavik_bot.shadow_bench.runner import run_single_shadow_case
    from slavik_bot import media_cache

    db = ex.ctx.db
    await MemoryEngine(db).ensure_schema()
    for n in (29, 30, 31):
        await db.save_message(CID, n, 2, "A", "a", None, "FUTURE" if n == 31 else "цвет?",
                              ts=1900000000+n, media_type="фото")
    await db.set_setting("chat_model", TERRA)
    await db.set_setting("style_coach_enabled", "0")
    branch = create_shadow_branch(db.path, base_data_dir=tmp_path)
    seen = []

    async def post(self, url, *, json, **kw):
        if not url.endswith("/responses"):
            return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})
        seen.append(json)
        if len(seen) == 1:
            output = [dict(type="reasoning", id="rs", encrypted_content="SHADOW-SECRET", summary=[]),
                      dict(type="function_call", name="chat_inspect_image", call_id="crop", id="fc",
                           arguments='{"message_id":29,"crop":[0,0,0.5,1],"view":"pixels"}')]
        else:
            output = [dict(type="message", role="assistant", content=[dict(type="output_text", text="Синий")])]
        return httpx.Response(200, json={"output": output})

    monkeypatch.setattr(LLMClient, "_provider_post", post)
    case = dict(case_id="shadow-vision", chat_id=CID, sender_id=2, origin_msg_id=30, tier="vision",
                reply_to_msg_id=29, historical_replay=True, prompts=["Какого цвета слева?"],
                checks={"expected_tools_all": ["chat_inspect_image"]},
                shadow_visual_bytes={29: png("blue")}, media_fixture_map={30: str(ex._ws_root() / "a.png")})
    result = await run_single_shadow_case(branch, case, ex.ctx.settings, effective_case_id="shadow-vision",
                                          context_mode="at_msg_id", case_timeout_sec=20)
    assert not result["execution_error"], result["execution_error"]
    assert len(seen) == 2, result["error"]
    assert "FUTURE" not in json.dumps(seen)
    assert json.dumps(seen[0]).count("data:image/jpeg;") == 2
    assert "SHADOW-SECRET" in json.dumps(seen[1]) and "SHADOW-SECRET" not in str(result)
    tool = next(item for item in seen[1]["input"] if item.get("type") == "function_call_output")
    assert tool["output"][-1]["type"] == "input_image", tool["output"]
    raw = base64.b64decode(tool["output"][-1]["image_url"].split(",")[1])
    assert Image.open(io.BytesIO(raw)).getpixel((2, 2))[2] > 240
    assert result["tools"] == ["chat_inspect_image"] and "Синий" in str(result["outbox"]["messages"])
    assert not media_cache.get_cached_media(CID, 29)
    assert (await db.get_message_by_id(CID, 31))["text"] == "FUTURE"


async def test_initial_image_400_does_not_restore_failed_pixels_on_next_step(llm):
    turn = MultimodalTurn(ObservationStore())
    urls = ["data:image/png;base64," + base64.b64encode(png(c)).decode() for c in ("blue", "green")]
    msgs = [{"role": "user", "content": [{"type": "text", "text": "Где синий?"},
                                         *({"type": "image_url", "image_url": {"url": u}} for u in urls)]}]
    seen = []

    async def post(url, *, json, **kw):
        seen.append(json)
        if len(seen) == 1:
            return httpx.Response(400, text="invalid image input[0].content[2]")
        return httpx.Response(200, json={"output": [{"type": "message", "content": [{"type": "output_text", "text": "ok"}]}]})

    llm._provider_post = post
    for _ in range(2):
        await llm.chat_complete(msgs, model=TERRA, use_responses=True, multimodal_turn=turn, allow_fallback=False)
    assert len(seen) == 3 and seen[1] == seen[2]
    assert urls[0] in str(seen[-1]) and urls[1] not in str(seen[-1])
    assert "HTTP 400" in str(seen[-1]) and urls[1] in str(msgs)


def test_compaction_preserves_get_tool_result_origin():
    turn = MultimodalTurn(ObservationStore())
    turn.add_tool("earlier", 1)
    turn.add_tool("later", 2)
    messages = [dict(role="tool", tool_call_id="earlier", content="[res#4: строки]\n" + "x"*260000)]
    results = {"res#4": "x"*260000}
    assert turn.compact(messages, {}, results)
    assert messages[0]["content"].startswith("[res#4") and len(results) == 1


@pytest.mark.parametrize("responses", [True, False])
async def test_rejected_duplicate_keeps_previous_accepted_call(llm, responses):
    turn = MultimodalTurn(ObservationStore())
    msgs = [dict(role="user", content="test")]
    frame = with_frame(turn, msgs, "old", 0)
    msgs.extend([assistant_call("cached"), dict(role="tool", tool_call_id="cached", content="cache")])
    turn.add_tool("cached", 1, [turn.store.reopen(frame.observation_id, call_id="cached", round_index=1)])
    seen = []

    async def post(url, *, json, **kw):
        seen.append(json)
        if len(seen) == 1:
            return httpx.Response(400, text="image rejected")
        if responses:
            return httpx.Response(200, json={"output": [{"type": "message", "content": [{"type": "output_text", "text": "ok"}]}]})
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    llm._provider_post = post
    for _ in range(2):
        await llm.chat_complete(msgs, model=TERRA, use_responses=responses, multimodal_turn=turn, allow_fallback=False)
    assert len(seen) == 3 and seen[1] == seen[2]
    assert str(seen[-1]).count("data:image/png;") == 1 and ("cached", frame.observation_id) in turn.rejected


async def test_like_ref_vault_id_is_local_even_with_cross_chat_sharing(ex):
    db = ex.ctx.db
    await MemoryEngine(db).ensure_schema()
    other = CID - 1
    await db.upsert_chat(other, "Other", "", "supergroup")
    await db.update_chat(other, cross_chat_visible=1)
    for chat_id in (CID, other):
        vid = await db.save_media_item(chat_id, 22, "photo", "", "", "", "",
                                       str(ex._ws_root() / "a.png"), "image/png")
        assert await db.get_media_item_for_chat(vid, CID)
        out = await ex.execute_outcome("find_chat_references", {"like_ref": f"vault:{vid}"})
        assert out.ok == (chat_id == CID), out.display_out
        assert not out.observations
