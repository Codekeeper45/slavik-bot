"""Offline Wave 1 contracts. Real SQLite, Pillow and art stages, no live Telegram or model calls."""
import asyncio
import io
import json
import os
import time
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
from PIL import Image, ImageDraw

from slavik_bot.art_diff import compute_image_diff
from slavik_bot.art_pipeline import ArtPipeline
from slavik_bot.art_spec import (ArtChange, ArtSpecV2, CastMember, extract_cast_from_scene_prompt,
                                 resolve_parent_art_state)
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.flight import Recorder
from slavik_bot.reference_boards import build_edit_box_mask
from slavik_bot.reference_plan import compile_reference_text
from slavik_bot.tool_domains.batch_helpers import format_art_refs_caption
from test_opus56_art_excellence import BAD, GOOD, FIRST, _LLM, _png, _texts
from test_v400_wave3_avatars_refs_boards_mask import cache, ex, wire
from test_v410_w12_work_state_and_batch_manifest import executor

GROUP = -1002882360485
CAST = [f"Guest {i}: a coat with the emblem of a lighthouse, silver buttons and a blue scarf" for i in range(35)]
PLAN = dict(prompt="A banquet", cast=CAST, checklist=[f"check {n}" for n in CAST],
            staging=[f"stage {n}" for n in CAST], shot="wide", beat="entrance",
            changes=[{"operation": "add", "target_ids": ["guest"]}], invariants=["table"])


@pytest.fixture
async def pipe(tmp_path):
    st = Settings(db_path=tmp_path / "art.db", cliproxy_api_key="test", openrouter_api_key="")
    db = Database(st.db_path)
    await db.connect()
    try:
        await db.upsert_chat(GROUP, "Группа", "TosterScriptChat", "supergroup")
        await db.upsert_chat(77, "ЛС", "Moustached_Spy", "private")
        for k, v in {"visual_qa_enabled": "1", "art_concepts_enabled": "0",
                     "image_model": "gpt-image-2.6", "art_repair_model": ""}.items():
            await db.set_setting(k, v)
        sender = NS(send_file_safe=AsyncMock(return_value=9001), send_burst=AsyncMock(return_value=[9002]))
        p = ArtPipeline(st, db, _LLM(st, plan=PLAN, qa=[GOOD]), sender)
        p._get_chat_roster = AsyncMock(return_value=[])
        p._archive_generated_to_chat_gallery = AsyncMock()
        yield p
    finally:
        await db.close()


async def draw(pipe, **kwargs):
    job = pipe.spawn_background_art(
        client=NS(get_me=AsyncMock(return_value=NS(id=999, username="bot"))),
        chat=await pipe.db.get_chat(77), chat_id=77, reply_to_msg_id=40,
        user_id=77, user_name="Embro", raw_request="Добавь гостя за стол", **kwargs)
    await asyncio.gather(*list(pipe._tasks))
    assert job.status == "done", job.error
    return job


async def test_full_plan_reaches_qa_and_both_tables(pipe):
    job = await draw(pipe)
    gen = await pipe.db.get_art_generation(77, 9001)
    row = await pipe.db.get_art_spec_by_delivery(77, 9001)
    assert row == await pipe.db.get_art_spec(row["spec_id"])
    for key in ("cast", "checklist", "staging", "changes", "invariants", "beat", "shot"):
        assert PLAN[key] == row["spec"][key] == json.loads(gen["plan_json"])[key]
    assert PLAN["checklist"][-1] in _texts(pipe.llm.seen["vision_art_qa"][0][-1]["content"])
    attempts = await pipe.db.list_art_attempts(77, job.job_id)
    assert [r["stage"] for r in attempts] == ["director", "render", "qa"]
    assert attempts[-1]["qa_report"]["report"] == GOOD
    assert ArtSpecV2.from_json(row["spec_json"]).to_dict() == row["spec"]
    spec = ArtSpecV2(cast=[CastMember(display_name="А")], changes=[ArtChange(operation="preserve")])
    assert ArtSpecV2.from_json(spec.to_json()) == spec


async def test_long_qa_and_cascade(pipe):
    db = pipe.db
    verdict = "длинная проверка " * 80
    fields = dict(raw_request="а"*11000, scene_prompt="б"*23000, ref_notes="в"*5500, qa_verdict=verdict)
    await db.save_art_generation(chat_id=77, msg_id=44, source_msg_id=33, job_id="j", **fields)
    row = await db.get_art_generation(77, 44)
    assert all(row[k] == v for k, v in fields.items())
    sid = await db.save_art_spec(chat_id=77, spec=ArtSpecV2(job_id="j"), delivered_msg_id=44)
    await db.save_art_attempt(chat_id=77, job_id="j", stage="qa", status="failed", qa_report={"text": verdict})
    assert (await db.list_art_attempts(77, "j"))[0]["qa_report"]["text"] == verdict
    pipe._save_art_original_sync(77, 44, FIRST, "image/png")
    async with db._write_lock:
        await Recorder(db)._erase_art_generations(77, [33])
        await db.conn.commit()
    assert not await db.get_art_spec(sid) and not await db.list_art_attempts(77, "j")
    assert not pipe.load_art_original_sync(77, 44)
    assert not await db.save_art_spec(chat_id=77, spec=ArtSpecV2(), source_msg_id=33)


@pytest.mark.parametrize("native,cid", [(False, 77), (True, 77), (True, GROUP)])
async def test_parent_before_direction_and_lineage(pipe, native, cid):
    mid = 840907
    scene = "scene " * 400 + "\nCAST (who is who, not text for the picture):\n- " + "\n- ".join(CAST)
    assert extract_cast_from_scene_prompt(scene) == CAST
    chain = ["первая просьба " * 30, *[f"правка {i}" for i in range(11)]]
    await pipe.db.save_art_generation(chat_id=cid, msg_id=mid, scene_prompt=scene, chain_spec=chain)
    sid = None
    if native:
        spec = ArtSpecV2(job_id="p", cast=CAST, chain_spec=chain, changes=["hat"], invariants=["coat"])
        sid = await pipe.db.save_art_spec(chat_id=cid, delivered_msg_id=mid, spec=spec)
    pipe._save_art_original_sync(cid, mid, _png(3), "image/png")
    pipe.run_prompt_master = AsyncMock(wraps=pipe.run_prompt_master)
    await draw(pipe, ref_msg_ids=[mid], ref_msg_pairs=[(cid, mid)], edit_mode=True,
               allowed_ref_chat_ids=[GROUP])
    kw = pipe.run_prompt_master.await_args.kwargs
    parent = kw["parent_state"]
    assert (parent.chat_id, parent.cast, parent.chain_spec) == (cid, CAST, chain)
    assert parent.lineage_quality == ("native" if native else "legacy")
    # Base image label stays concise (full CAST goes once via ParentArtState, never duplicated into QA/Slavik!)
    assert CAST[-1] not in kw["ref_image_labels"][0]
    text = _texts(pipe.llm.seen["prompt_master"][0][-1]["content"])
    assert chain[0] in text and chain[-1] in text and CAST[-1] in text
    if native:
        assert parent.changes == ["hat"] and parent.invariants == ["coat"]
    gen = await pipe.db.get_art_generation(77, 9001)
    assert gen["parent_art_msg_id"] == (mid if cid == 77 else 0)
    assert gen["chain_spec"][:-1] == chain and gen["plan"]["diff_metrics"]["comparable"]
    assert (await pipe.db.get_art_spec_by_delivery(77, 9001))["parent_spec_id"] == sid
    if cid == GROUP:
        assert "TosterScriptChat/840907" in pipe.sender.send_file_safe.await_args.kwargs["caption"]
    assert await resolve_parent_art_state(pipe.db, cid, [dict(kind="chat_msg", msg_id=mid, slot=2)]) is None


async def test_sync_legacy_parent(pipe):
    await pipe.db.save_art_generation(chat_id=77, msg_id=42, scene_prompt="x"*1200+"\nCAST:\n- Кот", raw_request="кот")
    pipe._save_art_original_sync(77, 42, _png(2), "image/png")
    pipe.run_prompt_master = AsyncMock(wraps=pipe.run_prompt_master)
    await pipe.generate_sync(client=NS(), chat=await pipe.db.get_chat(77), user_id=77, user_name="Embro",
                             raw_request="Добавь шляпу", ref_msg_ids=[42], edit_mode=True, review="off")
    state = pipe.run_prompt_master.await_args.kwargs["parent_state"]
    assert state.cast == ["Кот"] and state.chain_spec == ["кот"]


@pytest.mark.parametrize("tool", ["generate_art", "generate_sticker_set"])
async def test_same_number_two_chats(pipe, tool):
    e = executor(pipe.db, chat=77)
    c = e.ctx
    c.is_dm, c.shared_groups = True, [dict(chat_id=GROUP, title="Общая")]
    c.quotas = NS(check_and_consume=AsyncMock(return_value=NS(allowed=True)))
    spawn = Mock(return_value=NS(job_id="test"))
    c.art = NS(spawn_background_art=spawn, spawn_sticker_pack_sheet=spawn)
    result = await e.execute_outcome(tool, dict(prompt="Рядом", ref_msg_sources=["dm:9309", f"{GROUP}:9309"]))
    assert result.ok, result.raw_out
    kw = spawn.call_args.kwargs
    assert kw["ref_msg_pairs"] == [(77, 9309), (GROUP, 9309)]
    for cid, raw in ((77, FIRST), (GROUP, _png(3))):
        pipe._save_art_original_sync(cid, 9309, raw, "image/png")
    await draw(pipe, **{k: kw[k] for k in ("ref_msg_pairs", "ref_msg_ids", "ref_msg_chat_map", "allowed_ref_chat_ids")})
    assert pipe.llm.painted[0].refs == [FIRST, _png(3)]
    assert [e["chat_id"] for e in (await pipe.db.get_art_generation(77, 9001))["refs"]] == [77, GROUP]


async def test_avatar_sender_alias(ex):
    c = ex.ctx
    await c.db.set_setting("visual_qa_enabled", "0")
    await c.db.set_setting("art_concepts_enabled", "0")
    c.art.run_prompt_master = AsyncMock(return_value={"prompt": "portrait"})
    result = await ex.execute_outcome("generate_art", dict(prompt="Портрет", refs=["avatar:sender"],
                                                          participant_names=["@pavel"], include_sender_avatar=True))
    assert result.ok, result.raw_out
    await c.turn_album.seal()
    await asyncio.gather(*list(c.art._tasks))
    refs = (await c.db.get_art_generation(c.chat_id, 555))["refs"]
    assert len(refs) == 1 and refs[0]["user_id"] == c.sender_id


@pytest.mark.parametrize("html", [True, False])
def test_caption_uses_source_chat_and_private_label(html):
    entries = [dict(kind="chat_msg", msg_id=840907, chat_id=GROUP),
               dict(kind="vault", source_msg_id=840907, chat_id=GROUP),
               dict(kind="chat_msg", msg_id=840907, chat_id=99, label="private")]
    cap = format_art_refs_caption(entries, chat_id=77, chat_username="Moustached_Spy",
                                  chat_usernames={GROUP: "TosterScriptChat", 99: "secret"}, as_html=html)
    assert cap.count("https://t.me/TosterScriptChat/840907") == 1 and cap.count("#840907") == 2
    assert not any(word in cap for word in ("Moustached_Spy", "private", "secret"))


async def test_independent_repair_and_qa_numbering(pipe):
    pipe.llm = _LLM(pipe.settings, qa=[BAD, GOOD], slavik=[
        {"do": "redo", "mode": "in_place", "refs": [5], "fix": "match Image #5 exactly"},
        {"do": "send"}])
    pipe._download_safe_ref_url = AsyncMock(side_effect=[(_png(i), "image/png") for i in range(5)])
    job = await draw(pipe, ref_urls=[f"https://example.org/{i}" for i in range(5)])
    assert "match Image #2 exactly" in pipe.llm.painted[1].prompt
    assert "match Image #6 exactly" in _texts(pipe.llm.seen["vision_art_qa"][1][-1]["content"])
    assert len(await pipe.db.list_art_attempts(77, job.job_id)) == 5
    text = compile_reference_text("Images 2, 5 and 6 through 8 at 16:9 #840198", {5:"Image #2", 8:"Image #3"})
    assert text.count("unavailable reference") == 3 and "Image #2" in text and "Image #3" in text
    assert "16:9 #840198" in text


def image_bytes(im, **kwargs):
    buf = io.BytesIO()
    im.save(buf, "PNG", **kwargs)
    return buf.getvalue()


def test_micro_edit_diff_and_bad_inputs():
    image = Image.new("RGB", (200, 200))
    before = image_bytes(image)
    same = compute_image_diff(before, before)
    assert same.exact_pixel_match and same.global_changed_pct == 0 and same.diff_bbox is None
    image.paste("white", (25, 25, 35, 37))
    after = image_bytes(image)
    box = [25/200, 25/200, 35/200, 37/200]
    mask = build_edit_box_mask(before, box, feather_px=0)
    for args in (dict(target_box=box), dict(mask_bytes=mask)):
        diff = compute_image_diff(after, before, **args)
        assert diff.comparable and not diff.exact_pixel_match and diff.global_changed_pct == pytest.approx(0.3)
        assert diff.diff_bbox == box and diff.peak_tile_diff > 50 * diff.global_mean_diff
        assert diff.inside_changed_pct == 100 and diff.outside_changed_pct == diff.outside_mean_diff == 0
    for bad in (FIRST, b"broken"):
        d = compute_image_diff(bad, before)
        assert not d.comparable and d.comparison_reason and d.global_changed_pct is d.exact_pixel_match is None
    exif = Image.Exif()
    exif[274] = 6
    assert compute_image_diff(image_bytes(image, exif=exif), image_bytes(image.transpose(Image.Transpose.ROTATE_270))).exact_pixel_match


async def test_provider_rejections_and_meta_reset(wire):
    client, calls, errors = wire
    meta = {}
    errors.extend(["unsupported mask", "unsupported size"])
    await client.generate_image("звезда", ref_images=[(FIRST, "image/png")], edit_mode=True,
                                edit_box=[.2, .2, .4, .4], size="2048x1360", model="gpt-image-2.6", meta_out=meta)
    assert meta["mask_requested"] and not meta["mask_applied"] and meta["mask_rejected_by_provider"]
    assert meta["rejected_parameters"] == ["mask", "size"] and len(meta["fallback_history"]) == 2
    await client.generate_image("звезда", model="gpt-image-2.6", meta_out=meta)
    assert not meta["mask_requested"] and not meta["mask_rejected_by_provider"] and not meta["fallback_history"]


async def test_sheet_and_original_cache(pipe, tmp_path):
    assert (pipe._art_orig_cache_max_files, pipe._art_orig_cache_max_bytes) == (250, 500 * 1024**2)
    pipe._save_art_original_sync(77, 999, FIRST, "image/png")
    old = time.time() - 4 * 86400
    os.utime(pipe._art_orig_cache_dir() / "77_999.png", (old, old))
    assert pipe.load_art_original_sync(77, 999) is None
    await pipe.db.set_setting("visual_qa_enabled", "0")
    ids = []
    for i in range(3):
        pipe._save_art_original_sync(77, i+1, _png(i), "image/png")
        f = tmp_path / f"v{i}.png"
        f.write_bytes(_png(5+i))
        ids.append(await pipe.db.save_media_item(77, i+20, "photo", "a", "", "", "", str(f), "image/png"))
    sheet = Image.new("RGB", (400, 400), "white")
    for x in (100, 300):
        for y in (100, 300):
            ImageDraw.Draw(sheet).ellipse((x-40, y-40, x+40, y+40), fill="red")
    pipe.llm = _LLM(pipe.settings, renders=[image_bytes(sheet)])
    pipe._resolve_participant_across_chats = AsyncMock(side_effect=[(10+i, str(i), "") for i in range(4)])
    pipe._fetch_avatar = AsyncMock(side_effect=[(_png(10+i), "image/png") for i in range(4)])
    pipe._download_safe_ref_url = AsyncMock(side_effect=[(_png(20+i), "image/png") for i in range(3)])
    job = pipe.spawn_sticker_pack_sheet(client=NS(get_me=AsyncMock(return_value=NS(id=999, username="bot"))),
        chat=await pipe.db.get_chat(77), chat_id=77, reply_to_msg_id=40, user_id=77, user_name="Embro",
        raw_request="кот", count=4, participant_names=list("abcd"), ref_msg_ids=[1, 2, 3],
        ref_media_ids=ids, ref_urls=[f"https://example.org/{i}" for i in range(3)])
    await asyncio.gather(*list(pipe._tasks))
    assert job.status == "done", job.error
    assert len(pipe.llm.painted[0].refs) == 13


async def test_unverified_and_failed_render_are_facts(pipe):
    pipe.llm = _LLM(pipe.settings, qa=[])
    job = await draw(pipe)
    gen = await pipe.db.get_art_generation(77, 9001)
    assert job.qa_status == gen["plan"]["qa_status"] == "unverified"
    assert "OK" not in gen["qa_verdict"]
    qa = (await pipe.db.list_art_attempts(77, job.job_id))[-1]
    assert qa["status"] == "unverified" and qa["qa_report"]["failures"]
    pipe.llm.generate_image = AsyncMock(side_effect=RuntimeError("render unavailable"))
    failed = pipe.spawn_background_art(client=NS(), chat=await pipe.db.get_chat(77), chat_id=77,
        reply_to_msg_id=41, user_id=77, user_name="Embro", raw_request="кот", use_prompt_master=False)
    await asyncio.gather(*list(pipe._tasks))
    assert failed.status == "failed"
    attempt, = await pipe.db.list_art_attempts(77, failed.job_id)
    assert attempt["stage"] == "render" and attempt["status"] == "failed"
    assert attempt["error_code"] == "RuntimeError" and not attempt["delivered_msg_id"]


async def test_mask_facts_survive_draft_repair(pipe):
    pipe._save_art_original_sync(77, 13, _png(4), "image/png")
    pipe.llm = _LLM(pipe.settings, qa=[BAD, GOOD], slavik=[
        {"do": "redo", "mode": "in_place", "fix": "one letter"},
        {"do": "send"}])
    render = pipe.llm.generate_image

    async def with_mask(prompt, **kwargs):
        requested = bool(kwargs.get("mask_bytes"))
        kwargs["meta_out"].update(mask_requested=requested, mask_applied=False,
            mask_rejected_by_provider=requested, rejected_parameters=["mask"] if requested else [])
        return await render(prompt, **kwargs)

    pipe.llm.generate_image = with_mask
    job = await draw(pipe, edit_mode=True, ref_msg_ids=[13], edit_box=[.1, .1, .3, .3])
    plan = (await pipe.db.get_art_generation(77, 9001))["plan"]
    assert plan["mask_requested"] and plan["mask_rejected_by_provider"] and not plan["mask_applied"]
    assert plan["diff_metrics"]["outside_changed_pct"] > 0
    attempts = await pipe.db.list_art_attempts(77, job.job_id)
    assert attempts[1]["result"]["mask_rejected_by_provider"]
    assert not attempts[3]["result"]["mask_requested"]
    spec = (await pipe.db.get_art_spec_by_delivery(77, 9001))["spec"]
    assert spec["receipt"]["attempt_id"] == attempts[3]["attempt_id"]
    assert spec["receipt"]["reference_map"][0]["ref_id"] == "draft"
