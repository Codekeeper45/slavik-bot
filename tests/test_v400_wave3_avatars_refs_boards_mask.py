"""Wave 3: real SQLite, Pillow, Telethon types and serialized HTTP, no live chat/provider."""
import asyncio
import base64
import io
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import httpx
import pytest
from PIL import Image
from telethon import types
from telethon.errors import FloodWaitError

from slavik_bot import avatar_catalog as avatars, llm as provider
from slavik_bot.art_pipeline import ArtPipeline
from slavik_bot.avatar_catalog import AvatarCatalog, AvatarUnavailable
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.image_utils import _normalize_ref_image
from slavik_bot.llm import LLMClient
from slavik_bot.memory_engine import MemoryEngine
from slavik_bot.multimodal_turn import ObservationStore
from slavik_bot.quotas import QuotaManager
from slavik_bot.ref_engine import RefEngine
from slavik_bot.reference_boards import build_edit_box_mask, contact_sheet, reference_board
from slavik_bot.reference_plan import CapacityExceeded, LogicalRef, ReferencePlan, image_profile
from slavik_bot.sandbox_repl import SandboxManager, SandboxScope
from slavik_bot.tools import TOOL_SCHEMAS, ToolContext, ToolExecutor

CID, UID = -90123, 105
GPT = image_profile("cli", "gpt-image-2.6")


def png(color="orange", size=(96, 64)):
    out = io.BytesIO()
    with Image.new("RGB", size, color) as im:
        im.save(out, "PNG")
    return out.getvalue()


def photo(i):
    return NS(id=i, date="2026-01-01", sizes=[types.PhotoSize("x", 96, 64, 100)],
              video_sizes=[types.VideoSize("v", 512, 512, 90000)])


class History:
    def __init__(self):
        self.photos = [photo(i) for i in range(100, 63, -1)]
        self.downloaded = []

    async def get_me(self):
        return NS(id=900, first_name="Славик", username="slavik")

    async def get_participants(self, chat_id, **kwargs):
        return [NS(id=UID, first_name="Паша", username="pavel")]

    async def iter_profile_photos(self, uid, *, offset, limit):
        for p in self.photos[offset:offset + limit]:
            yield p

    async def download_media(self, p, file, thumb):
        assert file is bytes and isinstance(thumb, types.PhotoSize) and thumb is p.sizes[0]
        self.downloaded.append(p.id)
        return png((p.id, 120, 5))


@pytest.fixture(autouse=True)
def cache(monkeypatch):
    monkeypatch.setattr(avatars, "_pixels", avatars.OrderedDict())
    monkeypatch.setattr(avatars, "_cooldown", 0.0)


@pytest.fixture
async def ex(tmp_path):
    db = Database(tmp_path / "test.db")
    await db.connect()
    try:
        await db.upsert_chat(CID, "Shadow", "", "supergroup")
        settings = Settings(db_path=db.path, owner_id=UID, cache_dir=tmp_path / "cache")
        llm = NS(vision_describe=AsyncMock(return_value="[]"), generate_image=AsyncMock(return_value=(png(), "image/png")))
        sender = NS(send_file_safe=AsyncMock(return_value=555))
        ctx = ToolContext(client=History(), db=db, settings=settings, memory=None, memory_engine=MemoryEngine(db),
                          llm=llm, fish=None, quotas=QuotaManager(db, owner_id=UID), sender=sender,
                          art=ArtPipeline(settings, db, llm, sender), sandbox=SandboxManager(tmp_path, tmp_path / "worker.py"),
                          sandbox_scope=SandboxScope(CID, UID), chat=await db.get_chat(CID), chat_id=CID,
                          sender_id=UID, sender_name="Паша", msg_id=101, observation_store=ObservationStore(),
                          native_vision_active=True)
        yield ToolExecutor(ctx)
        ctx.observation_store.close()
    finally:
        await db.close()


async def test_paging_static_and_pinned_history(ex):
    c = ex.ctx
    cat = avatars.catalog_for(ex)
    result = []
    cursor = ""
    while True:
        page = await cat.list_avatars("@pavel", cursor=cursor)
        result.extend(page["items"])
        cursor = page["next_cursor"]
        if not cursor:
            break
        assert not cursor.isdecimal()
    assert [r["photo_id"] for r in result] == list(range(100, 63, -1))
    assert [r["index"] for r in result] == list(range(37))
    assert [r["ref"] for r in result] == [f"A-{i}" for i in range(1, 38)]
    assert len((await cat.list_avatars("sender", 99))["items"]) == 24
    assert result[0]["has_video"] and result[0]["is_current"] and not result[-1]["is_current"]
    assert (await cat.resolve("avatar:@pavel/1"))[1] == 99
    uid, pid, raw, mime, _ = await cat.resolve("A-1")
    assert uid == UID and mime == "image/png" and c.client.downloaded == [99, 100]
    c.client.photos.insert(0, photo(101))
    assert (await cat.resolve("avatar:sender"))[1] == 101
    assert (await cat.resolve("avatar:bot"))[0] == 900
    assert (await cat.resolve("A-1"))[2] == raw
    entry = dict(kind="avatar", user_id=uid, photo_id=pid, index=0)
    assert await c.art.load_recorded_ref(c.client, CID, entry) == (raw, mime)
    del c.client.photos[1]
    with pytest.raises(AvatarUnavailable, match="unavailable"):
        await cat.resolve("A-1")
    with pytest.raises(AvatarUnavailable, match="unavailable"):
        await c.art.load_recorded_ref(c.client, CID, entry)
    assert (await cat.resolve("A-37"))[1] == 64
    assert c.client.downloaded.count(100) == 1


async def test_cache_revocation_epoch_and_flood(ex):
    c = ex.ctx
    cat = avatars.catalog_for(ex)
    await cat.resolve("sender")
    await AvatarCatalog(c.client, CID, privacy_epoch=2).resolve(UID)
    await AvatarCatalog(c.client, CID - 1).resolve(UID)
    assert len(c.client.downloaded) == 3
    await c.memory_engine.forget_user(chat_id=CID, user_id=UID)
    assert list(avatars._pixels) == [(CID - 1, UID, 100, 0)]
    with pytest.raises(AvatarUnavailable):
        await cat.resolve("A-1")
    get = AsyncMock(side_effect=FloodWaitError(request=None, capture=31))
    other = AvatarCatalog(NS(get_profile_photos=get), CID)
    for _ in range(2):
        with pytest.raises(AvatarUnavailable, match="flood_wait"):
            await other.resolve(UID)
    assert get.await_count == 1


async def test_gallery_inspect_sdk_and_sticker_sweep(ex):
    c = ex.ctx
    result = await ex.execute_outcome("chat_info", dict(action="avatars", query="sender"), call_id="gallery")
    assert result.ok and "A-12" in result.display_out and "A-13" not in result.display_out, result.display_out
    assert "img#1" in result.display_out and len(result.observations) == 1
    for ref in ("avatar:@pavel/3", "A-2", "avatar:sender/all"):
        r = await ex.execute_outcome("chat_inspect_image", dict(file_path=ref), call_id=ref)
        assert r.ok and r.observations, r.display_out
    c.llm.vision_describe.assert_not_called()
    paths = await ex._sandbox_rpc("download_avatars", dict(refs=["A-1", "avatar:bot/2"]))
    board = await ex._sandbox_rpc("make_ref_board", dict(refs=paths, labels=["Паша", "Славик"]))
    assert board["width"] == 1840 and ex._read_ws_file(board["path"])[1]
    scan = await RefEngine(c.db, c.llm).deep_visual_search(
        client=c.client, chat_id=CID, query="кот", media_kind="sticker", observation_context=c,
        local_pack_items=[dict(pack_short="test", doc_id=i, index=i, bytes=png()) for i in range(2)])
    assert scan["sticker_sheets"][0]["ref"].startswith("img#")
    c.native_vision_active = False
    fallback = await ex.execute("chat_info", dict(action="avatars", query="bot", limit=3))
    assert "summary" in fallback and "img#" not in fallback


@pytest.mark.parametrize("n,width", [(2, 1840), (3, 1984)])
def test_board_pixels(n, width):
    source = io.BytesIO()
    with Image.new("RGBA", (80, 40), "red") as im:
        im.putpixel((40, 20), (255, 0, 0, 0))
        im.save(source, "PNG", exif=Image.Exif().tobytes())
    exif = Image.Exif()
    exif[274] = 6
    with Image.open(source) as im:
        rotated = io.BytesIO()
        im.save(rotated, "PNG", exif=exif)
    raw, meta = reference_board([rotated.getvalue()] * n, ["Женя"] * n)
    assert meta["width"] == width <= 2048 and _normalize_ref_image(raw)[0] == raw
    t = meta["tiles"][0]
    assert t["upscaled"] and t["source_size"] == [40, 80] and t["label"] == "A01 · Женя"
    x, y, right, bottom = t["box"]
    with Image.open(io.BytesIO(raw)) as board:
        assert board.width == width
        assert min(board.getpixel((x + 10, y + 10))) > 200  # letterbox
        assert board.getpixel(((x + right)//2, y + 10))[1] < 20
        assert board.crop((x, bottom, right, board.height - 16)).getextrema()[0][1] > 240
    _, sheet = contact_sheet([png(), b"broken"] * 12)
    assert len(sheet["tiles"]) == 24 and sheet["tiles"][1]["decode_error"]


def plan(n, explicit=0, edit=False, pack="auto"):
    return ReferencePlan([LogicalRef("file", png()) for _ in range(explicit)] + [
        LogicalRef("avatar", png((i, 50, 120)), "image/png", f"Лицо {i+1}", {"user_id": i+1, "photo_id": 100+i})
        for i in range(n)], edit, pack)


@pytest.mark.parametrize("n,extras,singles,triples", [(12, 0, 12, 0), (18, 0, 15, 1), (24, 0, 12, 4), (24, 8, 8, 8)])
def test_all_participants(n, extras, singles, triples):
    slots = plan(n, extras).layout(GPT)
    assert [len(s) for s in slots] == [1] * singles + [3] * triples
    assert [i for s in slots for i in s] == list(range(n+extras))


def test_profiles_and_capacity():
    for m in ("gpt-image-2", "custom/gpt-image-2.5", "gpt-image-2.6", "gpt-image-2.5-sunburst", "gpt-image-2-flare"):
        p = image_profile("gateway", m)
        assert p.max_inputs == 16 and p.supports_mask and p.high_res and p.max_payload_bytes == 24*1024*1024
    assert image_profile("google", "gemini-3-image").max_inputs == 14
    assert image_profile("cli", "old").max_inputs == 6
    for pack in ("auto", "pairs", "triples"):
        assert plan(18, 1, True, pack).layout(GPT)[0] == (0,)
    with pytest.raises(CapacityExceeded, match="capacity_exceeded"):
        plan(24).layout(image_profile("muse", "muse/image"))
    with pytest.raises(CapacityExceeded):
        plan(18, pack="exact").layout(GPT)


@pytest.fixture
async def wire(tmp_path):
    client = LLMClient(Settings(db_path=tmp_path / "test.db", cliproxy_base_url="http://image.test/v1",
                                cliproxy_api_key="test"))
    calls, errors = [], []

    def handle(req):
        calls.append(req)
        if errors:
            return httpx.Response(400, json={"error": {"message": errors.pop(0)}})
        return httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(png()).decode()}]})

    await client._http.aclose()
    client._http = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    try:
        yield client, calls, errors
    finally:
        await client.close()


async def test_wire_16_then_repack(wire, monkeypatch):
    client, calls, errors = wire
    meta = {}
    await client.generate_image("вместе", [(png(), "image/png")] * 16, model="gpt-image-2.6", meta_out=meta)
    assert calls[0].url.path == "/v1/images/edits" and calls[0].content.count(b'name="image[]"') == 16
    assert meta["logical_refs_submitted"] == meta["physical_inputs"] == 16
    monkeypatch.setattr(provider, "FALLBACK_REF_IMAGE_MODELS", ("gpt-image-1",))
    errors.extend(["route unavailable"] * 2)
    await client.generate_image("Image #18", reference_plan=plan(18), model="gpt-image-2.6", meta_out=meta)
    assert meta["actual_model"] == "gpt-image-1" and meta["logical_refs_submitted"] == 18
    assert meta["physical_inputs"] == 6 and calls[-1].content.count(b'name="image[]"') == 6
    assert b"Image #6 tile A18" in calls[-1].content and b"Image #18" not in calls[-1].content
    assert [m["tile_id"] for m in meta["mapping"]] == [f"A{i:02d}" for i in range(1, 19)]


async def test_mask_and_surgical_http_retry(wire):
    client, calls, errors = wire
    base, meta = png(size=(128, 128)), {}
    mask = build_edit_box_mask(base, [.25, .25, .75, .75], feather_px=0)
    assert mask == build_edit_box_mask(base, [32, 32, 96, 96], feather_px=0)
    with Image.open(io.BytesIO(mask)) as im:
        assert im.mode == "RGBA" and im.size == (128, 128)
        assert im.getpixel((32, 32))[3] == im.getpixel((95, 95))[3] == 0
        assert im.getpixel((31, 32))[3] == im.getpixel((96, 95))[3] == 255
    kwargs = dict(model="gpt-image-2.6", edit_mode=True, ref_images=[(base, "image/png")],
                  size="2048x1360", meta_out=meta)
    await client.generate_image("деталь", edit_box=[32, 32, 96, 96], **kwargs)
    assert b'name="mask"; filename="mask.png"' in calls[0].content and meta["mask_applied"] is True
    errors.extend(["unsupported mask", "unsupported size"])
    await client.generate_image("деталь", mask_bytes=mask, **kwargs)
    assert mask in calls[-3].content and mask not in calls[-2].content
    assert b"2048x1360" in calls[-2].content and b"2048x1360" not in calls[-1].content
    assert b'name="quality"' in calls[-1].content and meta["mask_applied"] is False
    errors.append("unsupported size")
    await client.generate_image("пейзаж", size="2048x2048", model="gpt-image-2.6")
    assert json.loads(calls[-2].content)["size"] == "2048x2048"
    assert "size" not in json.loads(calls[-1].content) and "quality" in json.loads(calls[-1].content)


async def test_repl_cast_mask_and_observation(ex):
    c = ex.ctx
    c.art.visual_qa_check = AsyncMock(return_value=(True, ""))
    args = dict(prompt="Паша и Славик", participant_names=["@pavel", "bot"], observe=True, review="off",
                size="2048x2048", use_prompt_master=False)
    out = await ex._sandbox_rpc("generate_art_to_file", args)
    assert out["observation"]["ref"] == "img#1" and len(out["refs"]) == 2
    assert [v["user_id"] for v in out["refs"]] == [UID, 900]
    assert all(v["photo_id"] == 100 for v in out["refs"])
    assert c.llm.generate_image.await_args.kwargs["size"] == "2048x2048"
    c.art.visual_qa_check.assert_not_awaited()
    mask = build_edit_box_mask(png(), [10, 10, 30, 30])
    (ex._ws_root() / "mask.png").write_bytes(mask)
    result = await ex._sandbox_rpc("generate_arts_to_files", {"items": [
        dict(args, refs=[out["path"], "avatar:sender/1"], edit_mode=True, mask_path="mask.png", review="always")]})
    assert result["succeeded"] == 1 and result["results"][0]["observation"]["ref"].startswith("img#"), result
    assert c.llm.generate_image.await_args.kwargs["mask_bytes"] == mask
    c.art.visual_qa_check.assert_awaited_once()


async def test_art_storage_keeps_large_cast(ex):
    c = ex.ctx
    await c.db.set_setting("visual_qa_enabled", "0")
    refs = [dict(kind="avatar", user_id=UID, name="Паша", photo_id=100-i, index=i) for i in range(24)]
    job = c.art.spawn_background_art(client=c.client, chat=c.chat, chat_id=CID, reply_to_msg_id=101,
                                     user_id=UID, user_name="Паша", raw_request="вся история", inputs=refs,
                                     use_prompt_master=False, size="2048x2048")
    await asyncio.gather(*list(c.art._tasks))
    assert job.status == "done", job.error
    saved = await c.db.get_art_generation(CID, 555)
    assert [e["photo_id"] for e in saved["refs"]] == list(range(100, 76, -1))
    assert saved["refs"][-1]["board_id"] == "B16" and saved["plan"]["physical_inputs"] == 16
    assert saved["plan"]["logical_refs_submitted"] == 24 and saved["plan"]["actual_model"] == job.model


def test_schema_budget():
    assert len(TOOL_SCHEMAS) == len({s["function"]["name"] for s in TOOL_SCHEMAS}) == 56
    assert len(json.dumps(TOOL_SCHEMAS, ensure_ascii=False)) < 30850


async def test_dispatch_pinned_edit_and_dm_attachment(ex, monkeypatch):
    from slavik_bot import dm_bridge
    c = ex.ctx
    await c.db.set_setting("visual_qa_enabled", "0")
    c.art.run_prompt_master = AsyncMock(return_value={"prompt": "Image #1"})
    mask = build_edit_box_mask(png(), [.1, .2, .8, .9])
    (ex._ws_root() / "area.png").write_bytes(mask)
    await ex._sandbox_rpc("list_avatars", {"user_ref": "sender"})
    c.client.photos.insert(0, photo(101))
    out = await ex.execute_outcome("generate_art", dict(prompt="Замени фон", edit_mode=True, refs=["A-2"],
                                                       pack="auto", size="2048x1360", mask_path="area.png"))
    assert out.ok and "queued" in out.display_out, out.display_out
    await c.turn_album.seal()
    await asyncio.wait_for(asyncio.gather(*list(c.art._tasks)), 5)
    assert c.art.jobs[-1].status == "done", c.art.jobs[-1].error
    recorded = await c.db.get_art_generation(CID, 555)
    assert recorded["refs"][0]["photo_id"] == 99 and recorded["refs"][0]["physical_slot"] == 1
    assert c.llm.generate_image.await_args.kwargs["mask_bytes"] == mask
    assert not list(c.settings.cache_dir.glob("art_mask_*"))
    monkeypatch.setattr(dm_bridge, "get_live_common_chat_ids", AsyncMock(return_value=[CID]))
    c.client.get_entity = AsyncMock(return_value=NS(id=UID, username="pavel"))
    media = await dm_bridge._resolve_dm_media(ex, "avatar:sender/1")
    assert media.data == png((99, 120, 5))
    c.client.photos.remove(next(p for p in c.client.photos if p.id == 99))
    with pytest.raises(dm_bridge._DMError, match="avatar_unavailable"):
        await dm_bridge._resolve_dm_media(ex, "avatar:sender/1")


async def test_no_video_fallback_and_get_api():
    video = photo(77)
    video.sizes = []
    client = NS(get_profile_photos=AsyncMock(return_value=[video]), download_media=AsyncMock())
    cat = AvatarCatalog(client, CID)
    item = (await cat.list_avatars(UID))["items"][0]
    assert item["availability"] == "unavailable" and item["has_video"]
    with pytest.raises(AvatarUnavailable):
        await cat.resolve(item["ref"])
    client.download_media.assert_not_called()


async def test_muse_capacity_never_degrades_to_text(wire):
    client, calls, _ = wire
    with pytest.raises(CapacityExceeded):
        await client.generate_image("все 24", model="muse/image", reference_plan=plan(24))
    assert calls == []


def test_mask_matches_downscaled_base_and_transparency_is_neutral():
    from slavik_bot.reference_boards import aligned_edit_mask
    base = png(size=(3072, 1536))
    small = _normalize_ref_image(base, "image/png")[0]
    box = [1536, 768, 3000, 1500]
    for mask in (aligned_edit_mask(base, small, box, None),
                 aligned_edit_mask(base, small, None, build_edit_box_mask(base, box))):
        with Image.open(io.BytesIO(mask)) as im:
            assert im.size == (2048, 1024)
            assert im.getpixel((1700, 800))[3] == 0 and im.getpixel((1000, 800))[3] == 255
    transparent = io.BytesIO()
    with Image.new("RGBA", (200, 200), (255, 0, 0, 0)) as icon:
        icon.save(transparent, "PNG")
    image, _ = reference_board([transparent.getvalue(), png()])
    with Image.open(io.BytesIO(image)) as im:
        assert all(abs(c - 222) < 3 for c in im.getpixel((400, 400)))


async def test_large_reference_log_survives_storage_and_forgetting(ex):
    c = ex.ctx
    entries = [dict(kind="avatar", name="А"*150, user_id=UID + i, photo_id=100+i,
                    physical_slot=i//3+1, tile_id=f"A{i+1:02d}", board_id=f"B{i//3+1:02d}") for i in range(48)]
    assert len(json.dumps(entries, ensure_ascii=False)) > 8000
    assert await c.db.save_art_generation(chat_id=CID, msg_id=1100, refs=entries,
                                          plan={"physical_inputs": 16, "logical_refs_submitted": 48})
    assert (await c.db.get_art_generation(CID, 1100))["refs"] == entries
    await c.memory_engine.forget_user(chat_id=CID, user_id=UID)
    assert (await c.db.get_art_generation(CID, 1100))["refs"] == entries[1:]
