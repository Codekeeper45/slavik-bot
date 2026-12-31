"""Real SQLite and PIL. Telegram, Decision and Vision run offline."""
import asyncio
import io
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from PIL import Image
from telethon.tl.types import MessageMediaPhoto

from slavik_bot import visual_identity as vi
from slavik_bot.art_pipeline import ArtPipeline
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.memory_engine.engine import MemoryEngine
from slavik_bot.multimodal_turn import ObservationStore
from slavik_bot.pack_entity_indexer import index_sticker_pack_entities
from slavik_bot.ref_engine import RefEngine
from slavik_bot.tools import ToolContext, ToolExecutor

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def ctx(tmp_path):
    settings = Settings(db_path=tmp_path / "test.db", google_genai_api_keys=(), opencode_go_api_key="")
    db = Database(settings.db_path)
    await db.connect()
    try:
        engine = MemoryEngine(db)
        await engine.ensure_schema()
        cid = -105
        await db.upsert_chat(cid, "Группа")
        llm = NS(settings=settings, score_chat_chunks=AsyncMock(), vision_describe=AsyncMock())
        ref = RefEngine(db, llm, engine)
        art = ArtPipeline(settings=settings, db=db, llm=llm, sender=NS())
        yield ToolContext(client=None, db=db, llm=llm, memory=None, quotas=None, sender=None,
                          art=art, fish=None, sandbox=None, settings=settings, chat=await db.get_chat(cid),
                          chat_id=cid, msg_id=10, sender_id=77, sender_name="Автор", is_owner_verified=False,
                          ref_engine=ref, observation_store=ObservationStore(), native_vision_active=True)
    finally:
        await db.close()


async def _anchor(ctx):
    path = ctx.db.path.parent / "anchor.png"
    Image.new("RGB", (90, 90), "green").save(path)
    return await ctx.db.save_media_item(ctx.chat_id, 0, "sticker", "Образец", "", "", "", str(path), "image/png")


async def test_parallel_targeted_reads_anchor_and_cap(ctx, monkeypatch):
    db = ctx.db
    vid = await _anchor(ctx)
    ctx.settings.opencode_go_api_key = "offline"
    for mid in range(1, 24):
        await db.save_message(ctx.chat_id, mid, 77, "Автор", "", None, "Сфера", media_type="фото")
    # A sequential implementation stalls at the first read. No timing ratio assumptions.
    barrier = asyncio.Barrier(3)

    def synchronized(fn):
        async def run(*args, **kwargs):
            await barrier.wait()
            return await fn(*args, **kwargs)
        return run

    for method in ("search_media_vault", "search_media_messages_for_chat", "get_media_item_for_chat"):
        monkeypatch.setattr(db, method, synchronized(getattr(db, method)))
    monkeypatch.setattr(db, "list_chat_media_only", AsyncMock(return_value=[]))
    monkeypatch.setattr(db, "list_media_messages_for_chat", AsyncMock(return_value=[]))
    ctx.llm.score_chat_chunks.return_value = ([(1, .9), (0, .41)], {})
    hits = await asyncio.wait_for(ctx.art.find_chat_visual_refs(
        None, ctx.chat_id, "Сфера", anchor_vault_ids=[vid], max_score_candidates=13, limit=1, download=False,
    ), timeout=3)
    labels = ctx.llm.score_chat_chunks.await_args.args[0]
    assert len(labels) == 13 and "[КАНОН-ЯКОРЬ]" in labels[0]
    assert hits[0]["vault_id"] == vid and hits[0]["prob"] == .41
    db.list_chat_media_only.assert_not_awaited()
    db.list_media_messages_for_chat.assert_not_awaited()


async def test_recent_pool_and_parallel_live_tokens(ctx, monkeypatch):
    for method in ("list_chat_media_only", "list_media_messages_for_chat"):
        monkeypatch.setattr(ctx.db, method, AsyncMock(wraps=getattr(ctx.db, method)))
    barrier = asyncio.Barrier(2)
    cached = NS(id=85, media=MessageMediaPhoto(), raw_text="alpha", sender=NS(first_name="A"), get_sender=AsyncMock())
    uncached = NS(id=86, media=MessageMediaPhoto(), raw_text="beta", sender=None, get_sender=AsyncMock(return_value=None))

    async def search(cid, *, search, limit):
        if search in ("alpha", "beta"):
            await barrier.wait()
            yield cached if search == "alpha" else uncached
        else:
            raise OSError("offline")

    client = NS(iter_messages=search, get_messages=AsyncMock(return_value=[cached]))
    pool = {"_lock": asyncio.Lock()}
    results = await asyncio.wait_for(asyncio.gather(*(
        ctx.art.find_chat_visual_refs(client, ctx.chat_id, q, download=False, shared_pool=pool)
        for q in ("alpha beta", "gamma", "delta")
    )), timeout=3)
    assert {r["msg_id"] for r in results[0]} == {85, 86}
    cached.get_sender.assert_not_awaited()
    uncached.get_sender.assert_awaited_once()
    ctx.db.list_chat_media_only.assert_awaited_once()
    ctx.db.list_media_messages_for_chat.assert_awaited_once()
    client.get_messages.assert_awaited_once_with(ctx.chat_id, limit=60)
    await ctx.art.find_chat_visual_refs(client, ctx.chat_id, "delta", download=False, skip_live_tg_recent=True)
    assert client.get_messages.await_count == 1


async def _cards(ctx):
    await ctx.db.save_message(ctx.chat_id, 11, 77, "Автор", "", None, "", media_type="фото")
    await vi.record(ctx.db, ctx.chat_id, 11, [
        dict(kind="label", name="Ёлка", where="центр", look="фанарт в шляпе", evidence="Ёлка"),
    ], caption="")
    ref = ctx.ref_engine
    await ref.upsert_visual_entity(chat_id=ctx.chat_id, slug="tree", name="Елка", aliases="Пихта",
                                   anchor_media_ids=[await _anchor(ctx)], must_have="зелёная хвоя",
                                   not_to_confuse_with="Куст")
    await ref.upsert_visual_entity(chat_id=ctx.chat_id, slug="bush", name="Куст",
                                   must_have="оранжевая полосатая крона")
    await ref.upsert_visual_entity(chat_id=ctx.chat_id, slug="cloud", name="Облако",
                                   must_have="оранжевый шарик")
    await ref.upsert_visual_entity(chat_id=0, slug="global", name="Глобус", must_have="полосатый")


async def test_traits_name_precedence_and_preload(ctx, monkeypatch):
    await _cards(ctx)
    ref = ctx.ref_engine
    cards = await ref.list_visual_entities(ctx.chat_id)
    assert len(cards) == 4
    assert (await ref.resolve_visual_entity(ctx.chat_id, "оранжевый полосатый"))["slug"] == "bush"
    assert not await ref.resolve_visual_entities(ctx.chat_id, "покажи шарик цвет")
    assert not await ref.resolve_visual_entities(ctx.chat_id, "оранжевый", include_trait_matches=False)
    monkeypatch.setattr(ref, "list_visual_entities", AsyncMock(side_effect=AssertionError("redundant load")))
    hits = await ref.resolve_visual_entities(ctx.chat_id, "Ёлка", appearance="оранжевый полосатый",
                                            preloaded_entities=cards)
    assert [h["slug"] for h in hits[:2]] == ["tree", "bush"]
    assert hits[0]["anchor_media_ids"] and hits[0]["must_have"] == "зелёная хвоя"
    assert hits[0]["not_to_confuse_with"] == "Куст"
    assert not await ref.resolve_visual_entities(ctx.chat_id, "Ёлка", preloaded_entities=[])


async def test_looks_sources_and_local_roster(ctx):
    assert (await vi.command(ctx, {"action": "looks"}))["entities"] == []
    await _cards(ctx)
    for query, expected in [
        ("", ["tree", "bush", "cloud"]), ("*", ["tree", "bush", "cloud"]),
        ("Ёлка", ["tree"]), ("Пихта", ["tree"]), ("полосатый", ["bush"]), ("Глобус", []),
    ]:
        result = await vi.command(ctx, dict(action="looks", query=query))
        assert result["sources"] == await vi.sightings(ctx.db, ctx.chat_id, query=query,
                                                       subject=0 if query else ctx.sender_id)
        assert [e["slug"] for e in result["entities"]] == expected
        if query == "Ёлка":
            assert result["sources"] and result["entities"][0]["anchor_media_ids"] == [1]


async def test_dispatch_sheet_preload_and_dm_fallback(ctx, monkeypatch):
    await _cards(ctx)
    executor = ToolExecutor(ctx)
    ref, art = ctx.ref_engine, ctx.art
    monkeypatch.setattr(ref, "list_visual_entities", AsyncMock(wraps=ref.list_visual_entities))
    monkeypatch.setattr(art, "find_chat_visual_refs", AsyncMock(wraps=art.find_chat_visual_refs))
    out = await executor._execute_inner("find_chat_references", {
        "queries": [{"query": "первый", "appearance": "зелёная хвоя"}, "Куст"],
    })
    assert "sheet:refs" in out and "vault:1" in out and "зелёная хвоя" in out
    ref.list_visual_entities.assert_awaited_once()
    a, b = art.find_chat_visual_refs.await_args_list
    assert a.kwargs["shared_pool"] is b.kwargs["shared_pool"]
    assert a.kwargs["max_score_candidates"] == b.kwargs["max_score_candidates"] == 32
    out = await executor._execute_inner("find_chat_references", {"query": "Елка"})
    assert "ref_media_ids=[1]" in out and "КАНОН-ЯКОРЬ" in out
    ctx.is_dm = True
    ctx.shared_groups = [ctx.chat, {"chat_id": -106, "title": "Вторая"}]
    ctx.chat_id = 77
    ctx.chat = {"chat_id": 77, "chat_type": "dm"}
    out = await executor._execute_inner("find_chat_references", {"query": "Пихта"})
    assert "ref_media_ids=[1]" in out and "_dm_fanout" not in out
    for call in art.find_chat_visual_refs.await_args_list[-2:]:
        assert call.kwargs["max_score_candidates"] == 24 and call.kwargs["skip_live_tg_recent"]


async def test_pack_indexer_portrait_roster_and_repeat(ctx, tmp_path):
    pack = tmp_path / "input"
    pack.mkdir()
    files = ["d.png", "c.png", "a.png", "b.png"]
    for file, color in zip(files, ("gold", "green", "red", "blue")):
        Image.new("RGBA", (80, 80), color).save(pack / file)
    (pack / "manifest.json").write_text(json.dumps(dict(
        short_name="sample", title="Пример", stickers=[{"filename": f} for f in files],
    )))
    common = dict(is_clean_single_portrait=True, is_humanization_or_alt=False, has_temporary_costume=False)
    observations = [
        dict(common, tile=1, name="Ёлка", base_look="корона", has_temporary_costume=True, temporary_props="корона"),
        dict(common, tile=2, name="Елка", base_look="зелёная хвоя, белые полосы"),
        dict(common, tile=3, name="Куст", base_look="белые полосы, красные листья"),
        dict(common, tile=4, name=""),
        dict(common, tile=8, name="За границей"),
    ]
    ctx.llm.vision_describe.return_value = json.dumps(observations)
    opts = dict(db=ctx.db, llm=ctx.llm, ref_engine=ctx.ref_engine, chat_id=ctx.chat_id,
                pack_short="sample", pack_dir=pack, media_vault_dir=tmp_path / "indexed")
    preview = await index_sticker_pack_entities(**opts, dry_run=True)
    assert preview["entities_indexed"] == 2 and not (tmp_path / "indexed").exists()
    assert not await ctx.ref_engine.list_visual_entities(ctx.chat_id)
    result = await index_sticker_pack_entities(**opts)
    assert result["ok"] and result["tiles_scanned"] == 4 and result["entities_indexed"] == 2
    assert result["roster_vault_id"] and result["pack_title"] == "Пример"
    assert result == await index_sticker_pack_entities(**opts)
    rows = await ctx.db.list_chat_media_only(ctx.chat_id)
    assert len(rows) == 3
    assert len(await (await ctx.db.conn.execute("SELECT * FROM visual_entities")).fetchall()) == 2
    entity = await ctx.ref_engine.resolve_visual_entity(ctx.chat_id, "Ёлка")
    assert entity["aliases"] == "Елка" and entity["not_to_confuse_with"].startswith("Куст")
    assert "хвоя" in entity["must_have"] and "корона" not in entity["must_have"]
    anchor = await ctx.db.get_media_item(entity["anchor_media_ids"][0])
    assert anchor["source_kind"] == "sticker_pack_anchor"
    with Image.open(anchor["file_path"]) as im:
        assert im.format == "PNG" and im.getpixel((0, 0)) == (0, 128, 0, 255)
    roster = await ctx.db.get_media_item(result["roster_vault_id"])
    assert roster["source_kind"] == "sticker_pack_roster"
    assert roster["title"] == "Справочник персонажей пака «Пример» (sample)"
    assert all(name in roster["tags"] for name in ("Ёлка", "Куст"))
    with Image.open(roster["file_path"]) as im:
        for x in (0, 320):
            assert len(im.crop((x + 10, 292, x + 310, 334)).getcolors(65536)) > 2
    assert len(list((tmp_path / "indexed").glob("*.png"))) == 3


async def test_parallel_sheets_no_manifest_and_invalid_vision(ctx, tmp_path):
    pack = tmp_path / "sticker_packs" / "sample"
    pack.mkdir(parents=True)
    for i in range(3):
        Image.new("RGB", (32, 32), (0, i * 90, 0)).save(pack / f"{i}.png")
    barrier = asyncio.Barrier(2)

    async def describe(raw, **kwargs):
        with Image.open(io.BytesIO(raw)) as im:
            assert im.format == "JPEG"
        await barrier.wait()
        return "[]"

    ctx.llm.vision_describe.side_effect = describe
    opts = dict(db=ctx.db, llm=ctx.llm, chat_id=ctx.chat_id, pack_short="sample", batch_size=2, concurrency=2)
    result = await asyncio.wait_for(index_sticker_pack_entities(**opts), timeout=3)
    assert result["tiles_scanned"] == 3 and not result["entities"]
    ctx.llm.vision_describe.side_effect = None
    ctx.llm.vision_describe.return_value = "invalid"
    with pytest.raises(ValueError):
        await index_sticker_pack_entities(**opts)
    assert not await ctx.db.list_chat_media_only(ctx.chat_id)


async def test_cached_download_and_existing_image_reuse(ctx, tmp_path, monkeypatch):
    from slavik_bot.media_gate import compute_dhash

    folder = tmp_path / "sticker_packs" / "cached"
    image = tmp_path / "original.png"
    Image.new("RGB", (64, 64), "purple").save(image)
    vid = await ctx.db.save_media_item(ctx.chat_id, 8, "sticker", "Оригинал", "", "", "", str(image),
                                       "image/png", dhash=compute_dhash(image.read_bytes()))

    async def download(client, short_name, *, cache_root):
        dest = cache_root / short_name
        dest.mkdir(parents=True)
        (dest / "one.png").write_bytes(image.read_bytes())
        return {"ok": True, "cache_dir": str(dest)}

    mock = AsyncMock(side_effect=download)
    monkeypatch.setattr(ctx.ref_engine, "download_sticker_pack_cached", mock)
    ctx.llm.vision_describe.return_value = json.dumps([
        dict(tile=1, name="Lumière", is_clean_single_portrait=True, base_look="фиолетовые глаза"),
    ])
    for _ in range(2):
        result = await index_sticker_pack_entities(db=ctx.db, llm=ctx.llm, chat_id=ctx.chat_id,
                                                   ref_engine=ctx.ref_engine, client=NS(), pack_short="cached")
        assert result["entities"][0]["anchor_vault_id"] == vid and not result["roster_vault_id"]
    assert mock.await_count == 1 and folder.is_dir()
    assert (await ctx.db.get_media_item(vid))["source_kind"] == "manual"
    assert len(await ctx.db.list_chat_media_only(ctx.chat_id)) == 1
    assert (await ctx.ref_engine.resolve_visual_entity(ctx.chat_id, "Lumière"))["anchor_media_ids"] == [vid]


async def test_cli_preview_uses_chat_model_without_mutation(ctx, tmp_path, monkeypatch):
    from scripts import index_sticker_pack_entities as cli

    await ctx.db.update_chat(ctx.chat_id, vision_model_override="test-model")
    pack = tmp_path / "sticker_packs" / "test"
    pack.mkdir(parents=True)
    Image.new("RGB", (48, 48), "yellow").save(pack / "1.png")
    vision = AsyncMock(return_value=json.dumps([dict(tile=1, name="Луна", is_clean_single_portrait=True)]))
    monkeypatch.setattr(cli.LLMClient, "vision_describe", vision)
    args = NS(db=ctx.db.path, chat_id=ctx.chat_id, pack="test", pack_dir=None, media_vault_dir=None,
              namespace="public_canon", vision_model=None, dry_run=True, no_roster_sheet=False,
              batch_size=16, concurrency=4)
    result = await cli.run(args)
    assert result["ok"] and result["entities_indexed"] == 1 and vision.await_args.kwargs["model"] == "test-model"
    assert not await ctx.db.list_chat_media_only(ctx.chat_id)
    assert not await ctx.ref_engine.list_visual_entities(ctx.chat_id)
    args.vision_model = "override"
    args.dry_run = False
    result = await cli.run(args)
    assert result["ok"] and vision.await_args.kwargs["model"] == "override"
    card, = await ctx.ref_engine.list_visual_entities(ctx.chat_id)
    assert card["namespace"] == "public_canon" and card["anchor_media_ids"] == [result["entities"][0]["anchor_vault_id"]]
