"""Wave 2 contracts. Real SQLite and Pillow, simulated Telegram and model responses."""
import base64
import io
import json
import threading
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import httpx
import pytest
from PIL import Image

from slavik_bot import art_pipeline
from slavik_bot.art_context import collect_reference_event_context
from slavik_bot.art_evidence import _resolve_advisor_candidates
from slavik_bot.art_spec import ArtChange, ArtSpecV2, CastMember, format_cast_line, inherit_cast
from slavik_bot.flight import Recorder
from slavik_bot.llm import LLMClient
from test_art_10of10_wave1 import GROUP, draw, image_bytes, pipe
from test_opus56_art_excellence import FIRST, _png, _texts


async def message(db, cid, mid, text, **kw):
    await db.save_message(cid, mid, 30, "Автор", "", kw.pop("reply", None), text, ts=mid, **kw)


async def test_shared_group_evidence_and_spec(pipe):
    db = pipe.db
    for mid in (2, 12, 23, 34, 45, 56, 68, 79):
        await message(db, GROUP, mid, f"событие {mid}", **(
            dict(reply=2, media_type="photo", media_desc="мяч на столе") if mid == 45 else {}))
    await message(db, GROUP, 46, "другая тема", thread_id=15)
    await message(db, -888, 45, "чужая группа")
    await message(db, 77, 45, "ЛС")
    db.get_message_by_id = AsyncMock(wraps=db.get_message_by_id)
    entries = [dict(kind="vault", chat_id=GROUP, source_msg_id=45, slot=1),
               dict(kind="chat_msg", chat_id=GROUP, msg_id=45, slot=2),
               dict(kind="chat_msg", chat_id=-888, msg_id=45)]
    text, sources = await collect_reference_event_context(db, 77, entries, allowed_chat_ids=[GROUP])
    assert [s.msg_id for s in sources] == [2, 23, 34, 45, 56, 68]
    assert all(c.args[0] == GROUP for c in db.get_message_by_id.await_args_list)
    assert all(x not in text for x in ("чужая группа", "другая тема", "ЛС"))
    assert sources[3].metadata["slots"] == [1, 2]
    pipe._save_art_original_sync(GROUP, 45, FIRST, "image/png")
    await draw(pipe, ref_msg_ids=[45], ref_msg_pairs=[(GROUP, 45)], allowed_ref_chat_ids=[GROUP])
    prompt = _texts(pipe.llm.seen["prompt_master"][0][-1]["content"])
    assert all(x in prompt for x in ("УЛИКИ ИЗ ВЫБРАННЫХ ИСТОЧНИКОВ", "событие 34", "событие 56",
                                     "мяч на столе", f"чат {GROUP} #45", "Автор"))
    row = await db.get_art_spec_by_delivery(77, 9001)
    brief = ArtSpecV2.from_json(row["spec_json"]).brief
    assert [(s.chat_id, s.msg_id) for s in brief.conversation_sources] == [(GROUP, s.msg_id) for s in sources]
    assert "событие 34" not in row["spec_json"]
    assert "событие 34" in _texts(pipe.llm.seen["vision_art_qa"][0][-1]["content"])


async def test_local_window_and_sync_vault(pipe):
    db = pipe.db
    for mid in range(1, 18):
        await message(db, 77, mid, f"строка {mid}")
    for mid, expected in [(3, [1, 2, 3, 4, 5]), (17, [17])]:
        _, sources = await collect_reference_event_context(db, 77, [dict(kind="chat_msg", msg_id=mid)])
        assert [s.msg_id for s in sources] == expected
    await message(db, GROUP, 9, "пришёл курьер")
    await message(db, GROUP, 10, "фото")
    await pipe.generate_sync(client=NS(), chat=await db.get_chat(77), user_id=77, user_name="Embro",
                             raw_request="Нарисуй этот момент", review="off", allowed_ref_chat_ids=[GROUP],
                             inputs=[dict(kind="vault", name="vault:2", data=FIRST, media_id=2,
                                          source_msg_id=10, chat_id=GROUP)])
    assert "пришёл курьер" in _texts(pipe.llm.seen["prompt_master"][0][-1]["content"])


def cast(n):
    return [dict(id=f"c{i}", name=f"Guest {i}", refs=[i], look=f"badge {i}", place="left",
                 action="singing", visible_in=["p1"]) for i in range(1, n + 1)]


@pytest.mark.parametrize("old,extra,complete", [(11, 4, False), (8, 6, True)])
def test_nds_and_strelok(old, extra, complete):
    expected = cast(old + extra)
    parent = expected[:old]
    targets = [m["id"] for m in expected[old:]]
    changes = [ArtChange(operation="preserve", target_ids=[m["id"] for m in parent]),
               dict(operation="add", target_ids=targets)]
    merged, facts = inherit_cast(parent, expected if complete else parent, changes)
    assert facts["comparable"] is True and facts["parent_rows_with_id"] == old
    assert len(merged) == (old + extra if complete else old)
    assert facts["not_mentioned"] == [] and facts["declared_removed"] == []


def test_legacy_and_structured_mixed_operations():
    member = CastMember(instance_id="x", display_name="Лев", ref_ids=["2"], appearance="gold")
    assert "Image #2" in format_cast_line(member) and "gold" in format_cast_line(member)
    before = [member, dict(id="c2", name="Кот", look="red"), dict(id="c3", name="Пёс", look="blue")]
    edits = [dict(operation="remove", target_ids=["Пёс"]), dict(operation="modify", target_ids=["x"], description="silver fur"),
             dict(operation="add", target_ids=["z"])]
    after = [dict(id="x", name="Лев"), dict(id="c2", name="Кот"), dict(id="z", name="Лис", look="orange")]
    merged, facts = inherit_cast(before, after, edits)
    assert facts["comparable"] is True and facts["declared_removed"] == ["c3"]
    assert facts["not_mentioned"] == [] and set(facts["appearance_inherited"]) == {"x", "c2"}
    by_id = {m["id"]: m for m in merged if isinstance(m, dict) and m.get("id")}
    assert by_id["x"]["appearance"] == "gold" and by_id["x"]["changed"] == ["silver fur"]
    assert by_id["c2"]["look"] == "red" and "c3" not in by_id
    # Renaming an existing id preserves former name/look instead of overwriting appearance silently
    renamed_merged, renamed_facts = inherit_cast(before, [dict(id="x", name="Тигр", look="striped")], [])
    assert renamed_facts["renamed"] == [dict(id="x", was="Лев", now="Тигр")]
    assert renamed_merged[0]["former"] == dict(name="Лев", look="gold")


async def test_edit_continuity_reaches_qa_input_and_journal(pipe):
    await pipe.db.save_art_spec(chat_id=77, delivered_msg_id=99, spec=ArtSpecV2(job_id="old", cast=cast(11)))
    pipe._save_art_original_sync(77, 99, _png(3), "image/png")
    pipe.llm.plan = dict(prompt="Change: add four.", cast=[dict(id="c1", name="Guest 1"), dict(id="c12", name="Guest 12", look="new")],
                         changes=[dict(operation="add", target_ids=["c12"], description="x"*1800)],
                         invariants=["original colours"] * 90)
    await draw(pipe, edit_mode=True, ref_msg_ids=[99])
    spec = (await pipe.db.get_art_spec_by_delivery(77, 9001))["spec"]
    assert spec["changes"] == pipe.llm.plan["changes"] and spec["invariants"] == pipe.llm.plan["invariants"]
    assert spec["cast_continuity"] == spec["plan"]["cast_continuity"]
    # Inherited full cast (all 11 old + 1 new = 12) keeps appearance without polluting checklist with raw JSON!
    assert len(spec["cast"]) == 12
    assert spec["cast"][0]["look"] == "badge 1"
    assert len(spec["cast_continuity"]["not_mentioned"]) == 10
    assert "Состав по плану правки" not in _texts(pipe.llm.seen["vision_art_qa"][0][-1]["content"])


async def test_forms_scope_archive_erasure(pipe):
    db = pipe.db
    labels = ["капитан", "цилиндр", "Бумыч"]
    ids = [await db.save_art_visual_form(GROUP, "user:10", name, "persona_variant",
                                         source={"chat_id": GROUP, "msg_id": i}, traits=["узор"])
           for i, name in enumerate(labels, 1)]
    await db.save_art_visual_form(GROUP, "20", "сосед", "avatar")
    await db.save_art_visual_form(77, "10", "личная", "avatar")
    await db.save_art_visual_form(-888, "10", "скрытая", "canon")
    assert len(await db.list_art_visual_forms(GROUP, subject_ids=["user:10"])) == 3
    ctx = dict(order_text="Портрет", allow_nsfw=False, allowed_chat_ids=[GROUP, -888])
    group, *_ = await pipe.art_director_context(GROUP, **ctx)
    assert "скрытая" not in group and "личная" not in group
    dm, *_ = await pipe.art_director_context(77, **dict(ctx, allowed_chat_ids=[GROUP]))
    assert all(name in dm for name in [*labels, "личная", "узор"]) and "скрытая" not in dm
    assert await db.archive_art_visual_form(ids[1])
    assert len(await db.list_art_visual_forms(GROUP, status="archived")) == 1
    await db.delete_messages_by_ids(GROUP, [1])
    assert [r["label"] for r in await db.list_art_visual_forms(GROUP, subject_ids=["user:10"])] == ["Бумыч"]
    async with db._write_lock:
        await Recorder(db).erase_locked(GROUP, user_id=10)
        await db.conn.commit()
    assert [r["label"] for r in await db.list_art_visual_forms(GROUP, status=None)] == ["сосед"]
    async with db._write_lock:
        await Recorder(db).erase_locked(GROUP)
        await db.conn.commit()
    assert not await db.list_art_visual_forms(GROUP, status=None)
    assert len(await db.list_art_visual_forms(77)) == 1
    await db.clear_chat_context(77)
    assert not await db.list_art_visual_forms(77)
    assert len(await db.list_art_visual_forms(-888)) == 1


async def test_crowd_contract_and_attempt(pipe):
    groups = [dict(id="g1", members=["c1", "c35"], location="garden", interaction="duet")]
    pipe.llm.plan = dict(prompt="Feast", cast=cast(35), groups=groups, staging=["garden"] * 90)
    await pipe.db.set_setting("art_director_model", "gpt-6.3-astra")
    original = pipe.llm.chat_complete

    async def respond(messages, **kw):
        reply = await original(messages, **kw)
        if kw["session_key"] == "prompt_master":
            reply["model"] = "actual-director"
        return reply

    pipe.llm.chat_complete = respond
    pipe._download_safe_ref_url = AsyncMock(return_value=(FIRST, "image/png"))
    job = await draw(pipe, ref_urls=[f"https://example.org/{i}" for i in range(35)])
    gen = await pipe.db.get_art_generation(77, 9001)
    spec = (await pipe.db.get_art_spec_by_delivery(77, 9001))["spec"]
    plan = json.loads(gen["plan_json"])
    assert plan["cast"] == spec["cast"] == cast(35)
    assert plan["groups"] == spec["groups"] == groups and len(plan["staging"]) == 90
    director_parts = pipe.llm.seen["prompt_master"][0][-1]["content"]
    assert sum(p["type"] == "image_url" for p in director_parts) == 35
    mapping = spec["receipt"]["reference_map"]
    assert len(mapping) == len(spec["references"]) == 35
    assert len({(m["physical_slot"], m["tile_id"]) for m in mapping}) == 35
    assert max(m["physical_slot"] for m in mapping) == len(pipe.llm.painted[0].refs)
    prompt = pipe.llm.painted[0].prompt
    assert "CAST (" in prompt and "GROUPS (blocking):" not in prompt and "visible_in:" not in prompt
    for member, place in zip(cast(35), mapping, strict=True):
        physical = f"Image {place['physical_slot']}"
        if place["tile_id"]:
            physical += " tile " + place["tile_id"]
        assert f"- {member['name']} (Image {member['refs'][0]}): {member['look']}" in spec["scene_prompt"]
        assert f"- {member['name']} ({physical}): {member['look']}" in prompt
    rules = pipe.llm.seen["prompt_master"][0][0]["content"]
    assert "каждый герой один раз" in rules and "КАЖДЫЙ герой отдельным абзацем" not in rules
    row = (await pipe.db.list_art_attempts(77, job.job_id))[0]
    assert row["actual_model"] == "actual-director" and row["requested_model"] == "gpt-6.3-astra"
    assert row["result"]["director_elapsed_ms"] == plan["director_elapsed_ms"] >= 0
    assert row["result"]["director_model"] == plan["director_model"] == "actual-director"
    assert plan["director_fallback_used"] and plan["director_effort"] == "medium" and plan["director_ref_count"] == 35


async def test_multicrop_and_shared_slot_guard(pipe):
    photo = Image.new("RGB", (600, 300), "red")
    photo.paste("blue", (300, 0, 600, 300))
    raw = image_bytes(photo)
    refs = art_pipeline._ArtRefs(
        images=[(raw, "image/png")], slots=[2], entries=[dict(kind="chat_msg", slot=2, ref_id="family")],
        labels=["Image #2"], gen_labels=["Image #2"], sources=["photo"], context=[], gaps="", gaps_en="",
        loaded=[], unresolved=[], names=[], uids=[])
    left = dict(slot=2, operation="isolate_subject", reason="group", subject="a", box=[0, 0, 500, 1000])
    right = dict(left, subject="b", box=[500, 0, 1000, 1000])
    plan = dict(cast=[dict(id="a", refs=[2]), dict(id="b", ref_ids=["family"])], crops=[left])
    assert await refs.apply_direction(plan, False) == []
    assert refs.images == [(raw, "image/png")]
    plan["crops"].append(right)
    assert await refs.apply_direction(plan, False) == [3, 4]
    assert refs.slots == [2, 3, 4] and refs.images[0][0] == raw
    assert [r["subject"] for r in refs.entries[1:]] == ["a", "b"]
    for i, color in [(1, (255, 0, 0)), (2, (0, 0, 255))]:
        with Image.open(io.BytesIO(refs.images[i][0])) as im:
            assert im.size == (300, 300) and im.getcolors() == [(90000, color)]
        assert refs.entries[i]["derived_from_slot"] == 2
        assert f"Image #{i+2}" in refs.gen_labels[i] and refs.sources[i] == "photo"

    # A failed first download must not shift the group or either derivative in the journal.
    pipe._download_safe_ref_url = AsyncMock(side_effect=[None, (raw, "image/png")])
    pipe.llm.plan = dict(plan, prompt="Two friends.")
    await draw(pipe, ref_urls=["https://example.org/missing", "https://example.org/group"])
    rendered = pipe.llm.painted[0]
    assert rendered.refs == [img for img, _ in refs.images]
    assert "Image #1..3 above" in rendered.prompt and "Image #3 (requested slot #4): isolated b" in rendered.prompt
    spec = (await pipe.db.get_art_spec_by_delivery(77, 9001))["spec"]
    assert [r["original_slot"] for r in spec["references"]] == [2, 2, 2]
    assert [r["crop_box"] for r in spec["references"]] == [None, left["box"], right["box"]]


async def test_parallel_director_only_previews(pipe, monkeypatch):
    original = image_bytes(Image.new("RGB", (1600, 900), "orange"))
    avatar = image_bytes(Image.new("RGB", (1500, 1500), "blue"))
    pipe._download_safe_ref_url = AsyncMock(return_value=(original, "image/png"))
    pipe._resolve_participant_across_chats = AsyncMock(return_value=(44, "Кот", ""))
    pipe._fetch_avatar = AsyncMock(return_value=(avatar, "image/png"))
    pipe.visual_qa_check = AsyncMock(wraps=pipe.visual_qa_check)
    real = art_pipeline._vision_part
    pair = threading.Barrier(2, timeout=5)
    sizes = []

    def encode(raw, mime, *args, **kw):
        if kw:
            sizes.append((kw["max_side"], kw["quality"]))
            if len(sizes) <= 2:
                pair.wait()
        return real(raw, mime, *args, **kw)

    monkeypatch.setattr(art_pipeline, "_vision_part", encode)
    await draw(pipe, ref_urls=[f"https://example.org/{i}" for i in range(11)], participant_names=["Кот"])
    assert sizes.count((896, 84)) == 11 and sizes.count((512, 80)) == 1
    parts = pipe.llm.seen["prompt_master"][0][-1]["content"]
    urls = [p["image_url"]["url"] for p in parts if p["type"] == "image_url"]
    assert len(urls) == 12
    for url, width in zip(urls, [896] * 11 + [512], strict=True):
        with Image.open(io.BytesIO(base64.b64decode(url.split(",")[1]))) as im:
            assert im.format == "JPEG" and im.width == width
    expected = [original] * 11 + [avatar]
    assert pipe.llm.painted[0].refs == expected
    assert [r for r, _ in pipe.visual_qa_check.await_args.kwargs["ref_images"]] == expected


@pytest.mark.parametrize("count,base,other", [(4, 1280, 1280), (5, 640, 1024), (10, 512, 896)])
async def test_preview_boundaries_and_edit_base(pipe, count, base, other):
    raw = image_bytes(Image.new("RGB", (1450, 400), "green"))
    await pipe.run_prompt_master("Смени цвет", {}, "Embro", [], edit_mode=True,
                                 ref_images=[(raw, "image/png")] * count,
                                 ref_entries=[dict(slot=i+1, kind="avatar" if i < 2 else "file")
                                              for i in range(count)])
    parts = pipe.llm.seen["prompt_master"][0][-1]["content"]
    urls = [p["image_url"]["url"] for p in parts if p["type"] == "image_url"]
    assert [Image.open(io.BytesIO(base64.b64decode(url.split(",")[1]))).width
            for url in urls] == [1280, base] + [other] * (count-2)


def test_advisor_provider_ids():
    llm = NS(settings=NS(opencode_go_api_key="test"))
    for model in ("muse-chat", "opencode-go/deepseek-v4.1-flash-fast"):
        assert _resolve_advisor_candidates(llm, model) == [model]


async def test_director_model_from_http_response(pipe):
    await pipe.db.set_setting("art_director_model", "gpt-6.3-astra")
    llm = LLMClient(pipe.settings)
    calls = []

    def respond(req):
        calls.append(json.loads(req.content))
        return httpx.Response(200, json={"model": "gpt-6.1-terra", "choices": [
            {"message": {"role": "assistant", "content": '{"prompt":"Portrait."}'}, "finish_reason": "stop"}]})

    await llm._http.aclose()
    llm._http = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    pipe.llm = llm
    try:
        plan = await pipe.run_prompt_master("Портрет", {}, "Embro", [])
        assert len(calls) == 1 and calls[0]["model"] == plan["director_requested_model"] == "gpt-6.3-astra"
        assert plan["director_model"] == "gpt-6.1-terra" and plan["director_model_reported"]
        assert plan["director_fallback_used"]
        assert plan["changes"] == plan["groups"] == plan["invariants"] == []
    finally:
        await llm.close()
