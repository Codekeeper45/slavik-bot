"""Wave 2. Real SQLite, sandbox scopes, media gate, Telethon types and HTTP serialization.
No network, real Telegram deliveries, production data or provider credentials.
"""
import asyncio
import gzip
import io
import json
import subprocess
import time
from datetime import datetime, timezone
from itertools import count
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import httpx
import pytest
from PIL import Image
from telethon.errors import ChatForwardsRestrictedError, PeerFloodError, UserPrivacyRestrictedError
from telethon.tl.types import DocumentAttributeAudio, PeerChat

from slavik_bot import art_evidence, dm_bridge as dm, style_coach as sc
from slavik_bot.burst_sender import PartialSendError
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.llm import LLMClient, ihkdev_safety_scope, is_ihkdev_strict_model
from slavik_bot.media_gate import MediaEgressGate
from slavik_bot.memory_engine import MemoryEngine
from slavik_bot.multimodal_turn import ObservationStore
from slavik_bot.sandbox_repl import SandboxManager, SandboxScope
from slavik_bot.tools import TOOL_SCHEMAS, ToolContext, ToolExecutor

CID, UID, AUTHOR = -901, 1234, 6789
MID = 236962
H, N, A = "custom/gemini-4-helium", "custom/gemini-4-neon", "custom/gpt-6.3-astra"
GLM = "custom/glm-5.3-flash"


def picture(fmt="PNG", animated=False):
    out = io.BytesIO()
    opts = dict(save_all=True, append_images=[Image.new("RGB", (40, 40), "green")]) if animated else {}
    Image.new("RGB", (40, 40), "red").save(out, fmt, **opts)
    return out.getvalue()


@pytest.fixture
async def ex(tmp_path):
    dm.invalidate_common_chats_cache()
    dm.reset_peer_flood_cooldown()
    db = Database(tmp_path / "wave2.db")
    await db.connect()
    try:
        await db.upsert_chat(CID, "Geometry901", "", "group")
        chat = await db.update_chat(CID, enabled=1, allow_nsfw=1)
        ids = count(8001)
        client = AsyncMock(return_value=NS(chats=[PeerChat(-CID)]))
        client.get_input_entity = AsyncMock(side_effect=lambda uid: uid)
        client.get_me = AsyncMock(return_value=NS(id=999))
        client.get_entity = AsyncMock(side_effect=lambda uid: NS(id=uid, first_name="Участник", username="member"))
        client.get_messages = AsyncMock(return_value=NS(
            id=MID, chat_id=CID, sender_id=AUTHOR, date=datetime.now(timezone.utc), raw_text="",
            voice=True, file=NS(name="voice.ogg", mime_type="audio/ogg"),
            document=NS(attributes=[DocumentAttributeAudio(11, voice=True)]),
        ))
        client.download_media = AsyncMock(return_value=b"OggSvoice")
        client.download_profile_photo = AsyncMock(return_value=picture())
        client.forward_messages = AsyncMock(side_effect=lambda *a, **k: NS(id=next(ids), chat_id=UID))
        sender = NS(
            send_burst=AsyncMock(side_effect=lambda *a, **k: [{"msg_id": next(ids), "clean_text": a[2]}]),
            send_file_safe=AsyncMock(side_effect=lambda *a, **k: next(ids)),
        )

        async def action(uid, fn):
            return await fn()

        sender.run_action_safe = AsyncMock(side_effect=action)
        llm = NS(check_image_safety=AsyncMock(return_value={"safe": True, "frames_checked": 1}))
        ctx = ToolContext(
            client=client, db=db, settings=Settings(owner_id=1, db_path=db.path), sender=sender,
            memory=None, memory_engine=MemoryEngine(db), quotas=None, art=None, fish=None, llm=llm,
            sandbox=SandboxManager(tmp_path, tmp_path / "worker.py"), sandbox_scope=SandboxScope(CID, UID),
            chat=chat, chat_id=CID, msg_id=236964, turn_id="geometry", sender_id=UID,
            sender_name="Участник", media_gate=MediaEgressGate(db, llm), observation_store=ObservationStore(),
        )
        yield ToolExecutor(ctx)
        ctx.observation_store.close()
    finally:
        await db.close()
        dm.invalidate_common_chats_cache()
        dm.reset_peer_flood_cooldown()


async def send(ex, **payload):
    return json.loads(await dm.execute_send_dm(ex, {"user": "sender", "reason": "попросил в группе", **payload}))


async def rows(db, sql="SELECT * FROM dm_turns"):
    return [dict(r) for r in await (await db.ro_conn.execute(sql)).fetchall()]


def advance(c):
    c.msg_id += 1
    c.turn_id = f"turn-{c.msg_id}"
    c.dm_sent_targets_in_turn.clear()


def test_dynamic_schema():
    params = dm.SEND_DM_SCHEMA["function"]["parameters"]
    assert params["required"] == ["user", "reason"]
    assert all(params["properties"][k]["maxItems"] == 10 for k in ("forward_msg_ids", "attachments"))
    assert len(json.dumps(dm.SEND_DM_SCHEMA, ensure_ascii=False)) < 900
    assert len(json.dumps(TOOL_SCHEMAS, ensure_ascii=False)) < 30850
    assert "send_dm" not in {spec["function"]["name"] for spec in TOOL_SCHEMAS}


async def test_geometry901_236964_logical_turns(ex):
    c = ex.ctx
    ws = ex._ws_root()
    (ws / "notes.txt").write_text("план")
    (ws / "a.png").write_bytes(picture())
    vid = await c.db.save_media_item(CID, 0, "photo", "", "", "", "", str(ws / "a.png"), "image/png")
    ref = c.observation_store.register(picture(), "ws:a.png").observation_id
    out = json.loads(await ex.execute("send_dm", {
        "user": "sender", "reason": "Перешли голосовое и файлы в личку", "text": "Держи",
        "forward_msg_ids": [MID], "attachments": [
            {"src": "ws:notes.txt", "caption": "план"}, {"src": f"vault:{vid}"}, {"src": ref},
        ],
    }))
    assert out["ok"] and out["status"] == "sent" and out["unanswered_turns"] == 1
    assert out["dm_msg_ids"] == [8001, 8002, 8003, 8004, 8005] and out["dm_msg_id"] == 8005
    assert [p["type"] for p in out["delivered"]] == ["text", "forward", "attachment", "attachment", "attachment"]
    assert not out["failed"] and c.sent_msg_ids_in_turn == []
    c.client.forward_messages.assert_awaited_once_with(UID, MID, from_peer=CID)
    assert c.sender.run_action_safe.await_count == 1
    assert c.sender.send_burst.await_args.kwargs["return_receipts"] is True
    assert c.sender.send_file_safe.await_args_list[0].kwargs["caption"] == "план"
    assert (await c.db.get_chat(UID))["allow_nsfw"] == 0
    assert len(await c.db.get_recent_messages(UID)) == 5
    receipts = await rows(c.db, "SELECT * FROM delivery_receipts ORDER BY msg_id")
    assert {r["delivery_group_id"] for r in receipts} == {out["delivery_group_id"]}
    assert [r["msg_id"] for r in receipts] == out["dm_msg_ids"]
    assert receipts[1]["source_msg_id"] == MID and all(r["chat_id"] == UID for r in receipts)
    turn, = await rows(c.db)
    assert turn["state"] == "sent" and turn["first_msg_id"] == 8001 and turn["first_sent_at"] >= turn["started_at"]
    advance(c)
    assert (await send(ex, attachments=[{"src": f"V-{vid}"}]))["unanswered_turns"] == 2
    advance(c)
    assert (await send(ex, text="третий"))["error"] == "unanswered_dm_limit"
    await c.db.save_message(UID, 9001, UID, "Участник", "", None, "Спасибо")
    assert (await send(ex, text="после ответа"))["unanswered_turns"] == 1


async def test_legacy_and_owner(ex):
    c = ex.ctx
    for mid, delta, kind in ((1, 44000, "proactive_dm"), (2, 20, "proactive_dm"), (3, 10, "")):
        await c.db.save_message(UID, mid, 999, "", "", None, "old", kind, is_bot=True, ts=time.time()-delta)
    assert (await send(ex, text="ещё"))["unanswered_turns"] == 2
    advance(c)
    assert (await send(ex, text="третий"))["error"] == "unanswered_dm_limit"
    assert (await c.db.reserve_dm_turn(UID, "owner", is_owner=True)) == ("", 3)
    assert (await c.db.reserve_dm_turn(UID, "owner", is_owner=True))[0] == "duplicate_dm_in_turn"


@pytest.mark.parametrize("payload", [
    {}, {"text": " "}, {"text": "x", "reason": ""}, {"forward_msg_ids": [True]},
    {"forward_msg_ids": [1]*11}, {"attachments": [{"src": "#1"}]*11},
    {"attachments": [{"src": "#1", "kind": "other"}]},
])
async def test_contract_rejections(ex, payload):
    out = await send(ex, **payload)
    assert not out["ok"] and out["status"] == "failed" and not out["dm_msg_ids"]
    assert not await rows(ex.ctx.db)
    ex.ctx.client.assert_not_called()


@pytest.mark.parametrize("flag", ["is_shadow", "origin_is_dm", "is_dm"])
async def test_no_shadow_or_dm_origin(ex, flag):
    setattr(ex.ctx, flag, True)
    assert not (await send(ex, text="x"))["ok"]
    ex.ctx.client.assert_not_called()
    ex.ctx.sender.send_burst.assert_not_called()


async def test_strict_membership_optout_and_ignore(ex):
    c = ex.ctx
    dm._COMMON_CHATS_CACHE[UID] = (time.monotonic(), {CID})
    c.client.side_effect = TimeoutError()
    assert (await send(ex, text="x"))["error"] == "not_in_current_group"
    assert await dm.get_live_common_chat_ids(c.client, UID, force_refresh=True) == {CID}
    c.client.side_effect = None
    await c.db.upsert_chat(UID, "Участник", "", "dm")
    await c.db.update_chat(UID, dm_opt_out=1)
    assert (await send(ex, text="x"))["error"] == "dm_opt_out"
    await c.db.update_chat(UID, dm_opt_out=0)
    await c.db.add_ignored_user(UID)
    assert (await send(ex, text="x"))["error"] == "user_ignored"
    c.sender.send_burst.assert_not_called()


@pytest.mark.parametrize("guard,reason", [
    ("noforwards", "noforwards"), ("other", "message_not_in_current_group"),
    ("ignored", "author_ignored"), ("forget", "source_erased"), ("group", "noforwards"),
])
async def test_forward_and_copy_provenance(ex, guard, reason):
    c = ex.ctx
    msg = c.client.get_messages.return_value
    if guard == "noforwards":
        msg.noforwards = True
    if guard == "group":
        c.chat["noforwards"] = True
    if guard == "other":
        msg.chat_id = -88
    if guard == "ignored":
        await c.db.add_ignored_user(AUTHOR)
    if guard == "forget":
        await c.memory_engine.forget_user(chat_id=CID, user_id=AUTHOR)
    ref = c.observation_store.register(picture(), f"msg:#{MID}").observation_id
    out = await send(ex, forward_msg_ids=[MID], attachments=[
        {"src": f"msg:#{MID}"}, {"src": f"#{MID}"}, {"src": ref},
    ])
    assert [f["error"] for f in out["failed"]] == [reason]*4
    assert not await rows(c.db) and not await c.db.get_chat(UID)
    c.sender.send_file_safe.assert_not_called()
    c.client.forward_messages.assert_not_called()


async def test_native_forward_restricted_cannot_retry_by_copy(ex):
    c = ex.ctx
    c.client.forward_messages.side_effect = ChatForwardsRestrictedError(None)
    out = await send(ex, forward_msg_ids=[MID], attachments=[{"src": f"#{MID}"}])
    assert [p["error"] for p in out["failed"]] == ["noforwards", "noforwards"]
    c.sender.send_file_safe.assert_not_called()


async def test_strict_vault_and_workspace(ex, tmp_path):
    c = ex.ctx
    external = tmp_path / "other.txt"
    external.write_bytes(b"private")
    (ex._ws_root() / "link").symlink_to(external)
    await c.db.upsert_chat(-1002, "other")
    await c.db.update_chat(-1002, cross_chat_visible=1)
    vid = await c.db.save_media_item(-1002, 0, "document", "", "", "", "", str(external), "text/plain")
    ref = c.observation_store.register(picture(), f"vault:{vid}").observation_id
    out = await send(ex, attachments=[{"src": x} for x in (
        f"vault:{vid}", ref, "ws:../other.txt", "/workspace/link", "ws:/etc/passwd", "img#111",
    )])
    assert not out["delivered"] and len(out["failed"]) == 6
    assert out["error"] == "vault_not_in_current_group"
    c.sender.send_file_safe.assert_not_called()


@pytest.mark.parametrize("source,dest", [(True, False), (False, True), (True, True), (False, False)])
async def test_gate_forward_and_disguised_image_document(ex, source, dest):
    c = ex.ctx
    c.chat["allow_nsfw"] = int(source)
    if dest:
        await dm.ensure_dm_chat_provisioned(c.db, UID)
        await c.db.update_chat(UID, allow_nsfw=1)
    c.client.download_media.return_value = picture()
    (ex._ws_root() / "photo.txt").write_bytes(picture())
    c.llm.check_image_safety.return_value = {"safe": False, "category": "nsfw", "score": 0.99}
    result = await send(ex, forward_msg_ids=[MID], attachments=[{"src": "ws:photo.txt", "kind": "document"}])
    assert [p["error"] for p in result["failed"]] == ["media_blocked", "media_blocked"]
    assert bool(c.llm.check_image_safety.await_args.kwargs.get("allow_nsfw")) == (source and dest)
    c.client.forward_messages.assert_not_called()
    c.sender.send_file_safe.assert_not_called()


async def test_unverified_lottie_and_multiframe(ex):
    c = ex.ctx
    ws = ex._ws_root()
    (ws / "a.tgs").write_bytes(b"unverified")
    (ws / "b.bin").write_bytes(gzip.compress(b'{"v":"5.0","layers":[]}'))
    for fmt in ("WEBP", "GIF"):
        (ws / fmt).write_bytes(picture(fmt, True))
    result = await send(ex, attachments=[{"src": "ws:" + name, "kind": "document"}
                                         for name in ("a.tgs", "b.bin", "WEBP", "GIF")])
    assert [p["error"] for p in result["failed"]] == ["unsupported_animation"]*2 + ["unverified_animation"]*2
    assert all(len(LLMClient._extract_safety_frames(call.args[0], call.kwargs["mime_type"])) == 2
               for call in c.llm.check_image_safety.await_args_list)
    c.sender.send_file_safe.assert_not_called()


@pytest.mark.parametrize("ext,codec", [("webm", "libvpx-vp9"), ("mp4", "mpeg4")])
async def test_video_gate_samples_real_frames(ex, ext, codec):
    c = ex.ctx
    path = ex._ws_root() / ("clip." + ext)
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=s=64x64:r=12:d=1",
                    "-c:v", codec, str(path)], check=True)
    c.client.download_media.return_value = path.read_bytes()
    c.llm.check_image_safety.side_effect = [{"safe": True}, {"safe": False, "score": .9},
                                           {"safe": True}, {"safe": True}]
    result = await send(ex, forward_msg_ids=[MID], attachments=[{"src": "ws:" + path.name, "kind": "document"}])
    assert c.llm.check_image_safety.await_count >= 2 and not result["delivered"]
    assert [f["error"] for f in result["failed"]] == ["media_blocked"] * 2


async def test_media_attributes_avatar_and_partial_receipts(ex):
    c = ex.ctx
    (ex._ws_root() / "sticker.webp").write_bytes(picture("WEBP"))
    await c.db.save_message(CID, MID, AUTHOR, "Автор", "", None, "", "голосовое", "голос о погоде")
    result = await send(ex, text="Привет", attachments=[
        {"src": f"#{MID}"}, {"src": "ws:missing.txt"}, {"src": "/workspace/sticker.webp", "kind": "sticker"},
        {"src": "avatar:sender"}, {"src": "avatar:sender/3"},
    ])
    assert not result["ok"] and result["status"] == "partial" and result["unanswered_turns"] == 1
    assert result["dm_msg_ids"] == [8001, 8002, 8003, 8004]
    assert [p["index"] for p in result["failed"]] == [1, 4]
    voice, sticker, avatar = c.sender.send_file_safe.await_args_list
    assert voice.kwargs["voice_note"] and voice.kwargs["attributes"][0].duration == 11
    assert sticker.kwargs["force_document"] and sticker.kwargs["attributes"][0].alt == ""
    assert avatar.kwargs["action"] == "photo" and c.client.await_count == 2
    assert (await rows(c.db))[0]["state"] == "partial"
    receipts = await rows(c.db, "SELECT * FROM delivery_receipts")
    assert len(receipts) == 4 and {r["delivery_group_id"] for r in receipts} == {result["delivery_group_id"]}
    # whoever replies to one of these files later meets its kind and content, not a bare "proactive_dm"
    stored = [dict(r) for r in await rows(c.db, f"SELECT * FROM messages WHERE chat_id={UID} ORDER BY msg_id")]
    assert [r["media_type"] for r in stored] == ["proactive_dm", "voice", "sticker", "photo"]
    assert f"#{MID}: голос о погоде | ЛС из группы" in stored[1]["media_desc"] and "/workspace/sticker.webp" in stored[2]["media_desc"]


async def test_concurrent_duplicate_and_restart(ex):
    c = ex.ctx
    async def burst(*a, **kw):
        assert (await rows(c.db))[0]["state"] == "reserved"
        await asyncio.sleep(0.02)
        return [{"msg_id": 55, "text": "a"}]
    c.sender.send_burst.side_effect = burst
    a, b = await asyncio.gather(send(ex, text="a"), send(ex, text="b"))
    assert {a["status"], b["status"]} == {"failed", "sent"}
    assert (a if not a["ok"] else b)["error"] == "duplicate_dm_in_turn"
    assert c.sender.send_burst.await_count == 1
    await c.db.close()
    c.db = Database(c.db.path)
    await c.db.connect()
    try:
        c.turn_id = "new-trace"
        c.dm_sent_targets_in_turn.clear()
        assert (await send(ex, text="again"))["error"] == "duplicate_dm_in_turn"
    finally:
        await c.db.close()


@pytest.mark.parametrize("outcome", [TimeoutError(), [], [0], [{"msg_id": None}]])
async def test_uncertain_outcome_never_retried(ex, outcome):
    c = ex.ctx
    c.sender.send_burst.side_effect = outcome if isinstance(outcome, Exception) else None
    c.sender.send_burst.return_value = outcome
    out = await send(ex, text="x")
    assert not out["ok"] and out["uncertain"] and not out["delivered"] and not await c.db.get_chat(UID)
    assert (await rows(c.db))[0]["state"] == "uncertain"
    assert (await send(ex, text="x"))["error"] == "duplicate_dm_in_turn"
    assert c.sender.send_burst.await_count == 1


async def test_known_rejection_partial_burst_and_peer_flood(ex):
    c = ex.ctx
    c.sender.send_burst.side_effect = UserPrivacyRestrictedError(None)
    assert (await send(ex, text="x"))["error"] == "privacy_restricted"
    assert not await rows(c.db)
    c.sender.send_burst.side_effect = PartialSendError([{"msg_id": 7, "text": "a"}], PeerFloodError(None))
    out = await send(ex, text="abc", forward_msg_ids=[MID])
    assert out["status"] == "partial" and out["dm_msg_ids"] == [7]
    assert (await c.db.get_message_by_id(UID, 7))["text"] == "a"
    assert (await rows(c.db))[0]["state"] == "partial"
    assert 1799 < dm._PEER_FLOOD_UNTIL - time.time() <= 1800
    assert (await send(ex, text="x"))["error"] == "peer_flood_cooldown"
    c.client.forward_messages.assert_not_called()


async def test_prune_erase_and_migration(ex):
    c = ex.ctx
    await c.db.reserve_dm_turn(UID, "old")
    async with c.db._write_lock:
        await c.db.conn.execute("UPDATE dm_turns SET started_at=?", (time.time() - 7*86400 - 1,))
        await c.db.conn.commit()
    assert await c.db.reserve_dm_turn(UID, "new") == ("", 1)
    assert [r["root_key"] for r in await rows(c.db)] == ["new"]
    await c.memory_engine.forget_user(chat_id=CID, user_id=UID)
    assert not await rows(c.db)
    await c.db.conn.execute("ALTER TABLE delivery_receipts DROP COLUMN delivery_group_id")
    await c.db.conn.commit()
    await c.db.close()
    await c.db.connect()
    assert "delivery_group_id" in {r["name"] for r in await rows(c.db, "PRAGMA table_info(delivery_receipts)")}


@pytest.fixture
async def llm():
    client = LLMClient(Settings(
        custom_llm_api_key="fixture", custom_llm_base_url="https://api.ikhdev.net/v1",
        custom_llm_models="gemini-4-helium,gemini-4-neon,gpt-6.3-astra,glm-5.3-flash,qwen3.8-max-0902",
        cliproxy_api_key="fixture", google_genai_api_keys=(),
    ))
    client._ihkdev_aup_risk_reason = AsyncMock(return_value="")
    try:
        yield client
    finally:
        await client.close()


@pytest.mark.parametrize("mode", ["world", "intent", "creative", "theory"])
@pytest.mark.parametrize("media", ["text", "image", "audio", "mixed"])
async def test_advisor_order_and_nsfw(llm, mode, media):
    args = dict(mode=mode, primary_model=H, fallback_model=GLM,
                has_image=media in ("image", "mixed"), has_audio=media in ("audio", "mixed"))
    assert sc.DEFAULT_CREATIVE_ADVISOR_MODEL == H and sc.DEFAULT_HELIUM_FALLBACK_CHAIN == (N, A)
    assert sc._build_advisor_candidate_chain(llm, **args)[:3] == [H, N, A]
    with ihkdev_safety_scope(allow_nsfw=True, chat_id=CID):
        assert not any(map(is_ihkdev_strict_model, sc._build_advisor_candidate_chain(llm, **args)))


async def invoke(route, llm, db):
    if route == "advisor":
        result = await sc.generate_multimodal_advisor_advice(
            llm, chat_id=CID, mode="theory", goal="Что слышно?", model=H,
            attachments=[{"kind": "audio", "mime": "audio/wav", "data": b"RIFFfixture"},
                         {"kind": "image", "mime": "image/png", "data": picture()}],
        )
        assert result["ok"]
        return result["model"]
    if route == "coach":
        result = await sc._call_style_llm(
            llm, mdl=H, sys_msg="голос", user_msg="привет", temperature=0.7, max_tokens=128,
            reasoning_effort="minimal", session_key="style_coach", timeout=15,
        )
        return result["model"]
    await db.set_setting("art_concepts_model", H)
    await db.set_setting("style_coach_model", GLM)
    meta = {}
    assert await art_evidence.concepts(db, llm, {"chat_id": CID}, "Пейзаж", composition="creative", meta_out=meta)
    if meta["model"] == A:
        assert meta["label"] == "Astra"
    return meta["model"]


@pytest.mark.parametrize("route", ["advisor", "coach", "art"])
async def test_404_transport_skip_and_recovery(route, ex, llm):
    calls, unavailable = [], {H, N}

    async def post(url, headers, json, **kw):
        model = "custom/" + json["model"]
        calls.append(model)
        assert url.startswith("https://api.ikhdev.net/")
        req = httpx.Request("POST", url)
        if route == "advisor":
            items = json["messages"][-1]["content"]
            assert {p["type"] for p in items} >= {"input_audio", "image_url"}
        if model in unavailable:
            return httpx.Response(404, request=req, json={"error": {"code": "model_not_found"}})
        return httpx.Response(200, request=req, json={
            "choices": [{"message": {"content": "Зелёный берег."}, "finish_reason": "stop"}],
        })

    llm._provider_post = post
    assert sc._style_coach_fallback_chain(H, llm)[:2] == [N, A]
    assert await invoke(route, llm, ex.ctx.db) == A
    assert calls == [H, N, A]
    assert all(llm._cooldown_remaining(m) > 0 for m in (H, N))
    assert sc._style_coach_fallback_chain(H, llm)[0] == A
    calls.clear()
    unavailable.clear()
    assert await invoke(route, llm, ex.ctx.db) == A
    assert calls == [A]  # no request, sleep or backoff for either cooled model
    for model in (N, H):
        calls.clear()
        llm._model_cooldowns[model] = (time.monotonic() - 1, "model_not_found")
        assert await invoke(route, llm, ex.ctx.db) == model
        assert calls == [model]


@pytest.mark.parametrize("route", ["advisor", "coach", "art"])
async def test_down_unlisted_and_relisting(route, ex, llm):
    calls = []

    async def complete(*a, model, **kw):
        calls.append(model)
        return {"content": "Река.", "model": model}

    llm.chat_complete = complete
    live = [N, A, GLM]

    async def get(url, **kw):
        if url.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": m.split("/")[1]} for m in live]})
        return httpx.Response(503 if "model-down" in url else 404)

    llm._http.get = get
    await llm.refresh_custom_model_status()
    llm._custom_down_models = {N.split("/")[1]}
    llm._custom_down_updated_mono = time.monotonic()
    assert all(sc._is_style_model_cooled(llm, m) and not sc._is_custom_model_available(llm, m) for m in [H, N])
    assert await invoke(route, llm, ex.ctx.db) == A
    llm._custom_down_updated_mono -= 301
    assert await invoke(route, llm, ex.ctx.db) == N
    llm._mark_model_cooldown(H, 404, "model_not_found")
    live.append(H)
    await llm.refresh_custom_model_status()
    assert await invoke(route, llm, ex.ctx.db) == H
    assert calls == [A, N, H]


async def test_art_generic_errors_configured_tail_and_nsfw(llm, ex):
    calls = []

    async def complete(*a, model, **kw):
        calls.append(model)
        if model != GLM:
            raise RuntimeError("upstream failed")
        return {"content": "Лес.", "model": model}

    llm.chat_complete = complete
    assert await invoke("art", llm, ex.ctx.db) == GLM
    assert calls == [H, N, A, GLM]
    calls.clear()
    with ihkdev_safety_scope(allow_nsfw=True, chat_id=CID):
        assert await invoke("art", llm, ex.ctx.db) == GLM
        assert calls == [GLM]


@pytest.mark.parametrize("event", ["edit", "optout", "forget", "policy"])
async def test_revoked_while_gate_running(ex, event):
    c = ex.ctx
    await dm.ensure_dm_chat_provisioned(c.db, UID)
    await c.db.update_chat(UID, allow_nsfw=1)
    c.client.download_media.return_value = picture()

    async def check(*a, **kw):
        if event == "edit":
            c.client.get_messages.return_value.edit_date = datetime.now(timezone.utc)
        elif event == "optout":
            await c.db.update_chat(UID, dm_opt_out=1)
        elif event == "forget":
            await c.memory_engine.forget_user(chat_id=CID, user_id=UID)
        else:
            await c.db.update_chat(UID, allow_nsfw=0)
        return {"safe": True}

    c.llm.check_image_safety.side_effect = check
    result = await send(ex, forward_msg_ids=[MID])
    assert result["error"] == {"edit": "source_changed", "optout": "dm_opt_out",
                               "forget": "reservation_revoked", "policy": "media_policy_changed"}[event]
    assert not await rows(c.db)
    c.client.forward_messages.assert_not_called()


async def test_cancel_after_rpc_start_is_uncertain(ex):
    c = ex.ctx
    c.sender.send_burst.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await send(ex, text="x")
    assert (await rows(c.db))[0]["state"] == "uncertain"
    assert (await send(ex, text="x"))["error"] == "duplicate_dm_in_turn"


async def test_parallel_different_roots_two_slots_across_connections(ex):
    db = ex.ctx.db
    second = Database(db.path)
    await second.connect()
    try:
        results = await asyncio.gather(*(conn.reserve_dm_turn(UID, str(n))
                                         for n, conn in enumerate([db, second, db, second])))
        assert sorted(err for err, _ in results) == ["", "", "unanswered_dm_limit", "unanswered_dm_limit"]
        assert len(await rows(db)) == 2
        async with db._write_lock:
            await db.conn.execute("UPDATE dm_turns SET started_at=?", (time.time() - 8*86400,))
            await db.flight.prune_locked()
            await db.conn.commit()
        assert not await rows(db)
    finally:
        await second.close()


async def test_generic_helium_and_soft_404(llm):
    calls = []

    async def post(url, headers, json, **kw):
        model = "custom/" + json["model"]
        calls.append(model)
        reply = ({"error": {"code": "model_not_found"}} if model != A else
                 {"choices": [{"message": {"content": "Ок"}, "finish_reason": "stop"}]})
        return httpx.Response(200, request=httpx.Request("POST", url), json=reply)

    llm._provider_post = post
    for _ in range(2):
        result = await llm.chat_complete([{"role": "user", "content": "Привет"}], model=H)
        assert result["model"] == A
        assert llm.effective_dialogue_route(H) == A
    assert calls == [H, N, A, A]


async def test_upload_flags_and_mime(ex):
    c = ex.ctx
    ws = ex._ws_root()
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono",
                    "-t", "1", "-c:a", "libopus", str(ws / "sound.ogg")], check=True)
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=s=64x64:r=12:d=1",
                    "-c:v", "mpeg4", str(ws / "circle.mp4")], check=True)
    (ws / "motion.gif").write_bytes(picture("GIF", True))
    c.llm.check_image_safety.return_value = {"safe": True, "frames_checked": 2}
    result = await send(ex, attachments=[
        {"src": "ws:sound.ogg", "kind": "voice"}, {"src": "ws:sound.ogg", "kind": "audio"},
        {"src": "ws:circle.mp4", "kind": "video_note"}, {"src": "ws:circle.mp4", "kind": "video"},
        {"src": "ws:motion.gif"},
    ])
    assert result["ok"] and result["unanswered_turns"] == 1
    voice, audio, note, video, gif = [item.kwargs for item in c.sender.send_file_safe.await_args_list]
    assert voice["voice_note"] and voice["attributes"][0].voice
    assert not audio["voice_note"] and audio["attributes"][0].duration == 1
    assert note["video_note"] and not video["video_note"] and video["supports_streaming"]
    assert not gif["nosound_video"] and type(gif["attributes"][0]).__name__ == "DocumentAttributeAnimated"


async def test_reservation_precedes_membership_rpc_and_releases_on_failure(ex):
    c = ex.ctx
    seen = []

    async def offline(req):
        seen.extend(await rows(c.db))
        raise TimeoutError()

    c.client.side_effect = offline
    result = await send(ex, text="Привет")
    assert result["error"] == "not_in_current_group"
    assert seen[0]["state"] == "reserved" and not await rows(c.db)
    c.client.side_effect = None
    assert (await send(ex, text="Привет"))["ok"]
