"""Contract tests for Joint Master Plan v2 Wave v2.1 (Honest Data):
1. inherit_cast preserves all 15/15 character appearances across 5 sequential edits, tracks removed/renamed/carried/empty/legacy parents, and never pollutes checklist.
2. rename_past_refs replaces stale Image #N / Референс #N numbers from previous orders with human-readable past ref labels.
3. edit_zones isolates real localized edit zones even under global VAE repaint noise (shift ~8-12/255) and marks full repaints cleanly.
4. Honest QA severity: a minor defect in `defects` is NOT silently escalated to critical by `anatomy_observations`.
5. edit_mode keeps lean delta prompt without GROUPS/CAST dump while storing full inherited cast in SQLite art_specs.
"""
from __future__ import annotations

import io
import json

import pytest
from PIL import Image, ImageDraw

from slavik_bot import art_pipeline
from slavik_bot.art_diff import edit_zones, measure_edit
from slavik_bot.art_pipeline import ArtPipeline
from slavik_bot.art_spec import ParentArtState, inherit_cast, past_ref_names, record_cast_continuity, rename_past_refs
from slavik_bot.config import Settings
from test_art_10of10_wave1 import draw, image_bytes, pipe
from test_opus56_art_excellence import _png


def test_inherit_cast_five_sequential_edits_and_edge_cases():
    # Start with 15 structured characters (like nds_tree_add4)
    initial = [
        {"id": f"c{i}", "name": f"Hero {i}", "refs": [1], "look": f"distinct look #{i}"}
        for i in range(1, 16)
    ]
    current = initial
    for step in range(1, 6):
        # Director returns only 1 modified hero (without repeating look!) and leaves the other 14 untouched
        new_rows = [{"id": f"c{step}", "name": f"Hero {step}"}]
        changes = [{"operation": "modify", "target_ids": [f"c{step}"], "description": f"edit step {step}"}]
        current, facts = inherit_cast(current, new_rows, changes)
        assert facts["comparable"] is True
        assert len(current) == 15
        assert f"c{step}" in facts["appearance_inherited"]
        assert len(facts["not_mentioned"]) == 14
    # After 5 edits, ALL 15/15 characters still retain their original appearance AND none retain stale `refs`!
    assert all(m.get("look") == f"distinct look #{idx}" for idx, m in enumerate(current, 1))
    assert all("refs" not in m for m in current if m.get("carried"))

    # Empty parent and legacy prose parent are explicitly reported as comparable=False (fact, not verdict)
    _, empty_facts = inherit_cast([], [{"id": "c1", "name": "New", "look": "blue"}], [])
    assert empty_facts["comparable"] is False and empty_facts["parent_rows_with_id"] == 0
    _, legacy_facts = inherit_cast(["Spherical ornament characters from the references"], [{"id": "c1", "name": "Kimi"}], [])
    assert legacy_facts["comparable"] is False and legacy_facts["parent_rows"] == 1

    # record_cast_continuity NEVER pollutes checklist with raw JSON
    plan = {"cast": [{"id": "c1", "name": "Hero 1"}], "changes": [], "checklist": ["Keep tree"]}
    record_cast_continuity(plan, ParentArtState(cast=initial))
    assert len(plan["cast"]) == 15
    assert plan["checklist"] == ["Keep tree"]


def test_rename_past_refs_rewrites_stale_image_numbers():
    names = past_ref_names([
        {"slot": 1, "kind": "chat_msg", "chat_id": -1001, "msg_id": 839158},
        {"slot": 2, "kind": "vault", "media_id": 18768, "title": "Кими — Nejroseti55"},
        {"slot": 3, "kind": "avatar", "name": "Ася"},
    ])
    record = {
        "cast": [{"id": "c1", "name": "Кими", "refs": [2], "look": "Take colors from Image #2 and pose from референс 3"}],
        "scene": "Base Reference: Image 1 with Image 2 and Image 3.",
    }
    cleaned = rename_past_refs(record, names)
    assert "Image #2" not in cleaned["cast"][0]["look"]
    assert "сейф #18768" in cleaned["cast"][0]["look"]
    assert "аватар Ася" in cleaned["cast"][0]["look"]
    assert "refs" not in cleaned["cast"][0]
    assert cleaned["cast"][0]["past_refs"] == ["прошлый реф: сейф #18768 Кими — Nejroseti55"]
    assert "Image 1" not in cleaned["scene"] and "чат -1001 #839158" in cleaned["scene"]


def test_edit_zones_separates_localized_edit_from_global_vae_shift():
    # Base 512x512 textured image
    base_im = Image.new("RGB", (512, 512), (80, 100, 120))
    dr_b = ImageDraw.Draw(base_im)
    for y in range(0, 512, 32):
        dr_b.line((0, y, 512, y), fill=(90, 110, 130), width=2)
    # Edited: +8 global VAE color shift EVERYWHERE + strong localized patch at [0.6..0.75, 0.2..0.35]
    edit_im = Image.new("RGB", (512, 512), (88, 108, 128))
    dr_e = ImageDraw.Draw(edit_im)
    for y in range(0, 512, 32):
        dr_e.line((0, y, 512, y), fill=(98, 118, 138), width=2)
    dr_e.rectangle((310, 110, 390, 185), fill=(250, 40, 200))

    b_buf, e_buf = io.BytesIO(), io.BytesIO()
    base_im.save(b_buf, format="PNG")
    edit_im.save(e_buf, format="PNG")

    ez = edit_zones(e_buf.getvalue(), b_buf.getvalue())
    assert ez["comparable"] is True and ez["full_repaint"] is False
    assert 6.0 <= ez["shift"] <= 10.5
    assert ez["zones_total"] == 1 and ez["zones"][0]["id"] == "A"
    x1, y1, x2, y2 = ez["zones"][0]["box"]
    assert 0.55 <= x1 <= 0.65 and 0.72 <= x2 <= 0.82
    assert 0.15 <= y1 <= 0.25 and 0.32 <= y2 <= 0.42

    # Full repaint (shift >= 40) reports full_repaint=True
    rep_im = Image.new("RGB", (512, 512), (210, 40, 30))
    r_buf = io.BytesIO()
    rep_im.save(r_buf, format="PNG")
    ez_full = edit_zones(r_buf.getvalue(), b_buf.getvalue())
    assert ez_full["comparable"] is True and ez_full["full_repaint"] is True

    # measure_edit wraps both raw metrics and edit_zones
    m = measure_edit(e_buf.getvalue(), b_buf.getvalue())
    assert m["zones"]["zones"][0]["id"] == "A" and m["zones"]["full_repaint"] is False


@pytest.mark.asyncio
async def test_minor_defect_not_promoted_to_critical_by_anatomy_observation(tmp_path):
    """When Visual QA explicitly marks a defect as `minor` in `defects`, `anatomy_observations: defect` MUST NOT
    silently promote it to critical and trigger unwanted repairs (Opus 5.6 finding #3 across 198 QA replies)."""
    buf = io.BytesIO()
    Image.new("RGBA", (600, 600), (80, 120, 160, 255)).save(buf, format="PNG")
    img = buf.getvalue()

    class MinorLLM:
        async def chat_complete(self, messages, **kw):
            return {"content": json.dumps({
                "ok": True, "severity": "minor", "problems": [],
                "transcribed_text": [], "visible_text_count": 0,
                "anatomy_observations": [{"region": "round characters", "visible": "no hands touching trophy", "assessment": "defect"}],
                "defects": [{"where": "BR", "what": "статуэтка стоит между шарами без рук", "how_to_fix": "add hands", "severity": "minor"}],
            })}

    pipe_m = ArtPipeline(Settings(db_path=tmp_path / "min.db", cliproxy_api_key="k"), None, MinorLLM(), None)
    ok, hint = await pipe_m.visual_qa_check(img, "image/png", "ceremony", "gpt-6.1-terra", False)
    assert ok is True
    assert "статуэтка стоит между шарами" in hint


@pytest.mark.asyncio
async def test_edit_mode_keeps_lean_delta_prompt_without_cast_or_groups_dump(pipe):
    pipe._save_art_original_sync(77, 50, _png(2), "image/png")
    pipe.llm.plan = {
        "prompt": "Base Reference: Image 1.\nChange: Replace whale and crown with pink bow.\nPreserve: Slavik and Zeus.\nConstraints: No whale.",
        "cast": [
            {"id": "Slavik", "name": "Slavik", "refs": [1], "look": "blonde sailor", "place": "center", "action": "holds server"},
            {"id": "Zeus", "name": "Zeus", "refs": [1], "look": "white beard", "place": "right", "action": "recoils"},
        ],
        "groups": [{"id": "g1", "members": ["Slavik", "Zeus"], "location": "foreground", "interaction": "contrast"}],
        "changes": [{"operation": "modify", "target_ids": ["server_emblem"]}],
        "invariants": ["Slavik", "Zeus"],
    }
    await draw(pipe, edit_mode=True, ref_msg_ids=[50])
    painted_prompt = pipe.llm.painted[0].prompt
    assert "GROUPS (blocking):" not in painted_prompt
    assert "CAST (who is who" not in painted_prompt
    spec = (await pipe.db.get_art_spec_by_delivery(77, 9001))["spec"]
    assert len(spec["cast"]) == 2 and len(spec["groups"]) == 1


@pytest.mark.asyncio
async def test_multicrop_resolves_character_name_and_forbids_expression_freeze():
    photo = Image.new("RGB", (600, 300), "cyan")
    photo.paste("orange", (300, 0, 600, 300))
    raw = image_bytes(photo)
    refs = art_pipeline._ArtRefs(
        images=[(raw, "image/png")], slots=[1], entries=[dict(kind="file", slot=1, ref_id="r1")],
        labels=["Image #1"], gen_labels=["Image #1"], sources=["show.jpg"], context=[], gaps="", gaps_en="",
        loaded=[], unresolved=[], names=[], uids=[], requested_count=1,
    )
    plan = {
        "cast": [
            {"id": "c1", "name": "Toaster", "refs": [1]},
            {"id": "c2", "name": "Gemini", "refs": [1]},
        ],
        "crops": [
            {"slot": 1, "operation": "isolate_subject", "reason": "multiple characters", "subject": "c1", "box": [0, 0, 500, 1000]},
            {"slot": 1, "operation": "isolate_subject", "reason": "multiple characters", "subject": "c2", "box": [500, 0, 1000, 1000]},
        ],
    }
    cropped = await refs.apply_direction(plan, edit_mode=False)
    assert cropped == [2, 3]
    assert "isolated c2 (Gemini) from group slot 1" in refs.gen_labels[2]
    assert "DO NOT copy static facial expression" in refs.gen_labels[2]


# ---- Wave v2.2 contract tests ----

@pytest.mark.asyncio
async def test_v22_system_prompt_char_budgets(tmp_path):
    """Hard character ceilings on all 4 director variants and both Visual QA variants (Opus 5.6 budgets)."""
    img1 = _png(1, size=(512, 512))
    img2 = _png(2, size=(512, 512))
    seen: list[str] = []

    class CaptureLLM:
        async def chat_complete(self, messages, **kw):
            seen.append(str(messages[0]["content"]))
            return {"content": json.dumps({"ok": True, "prompt": "Clean full-bleed scene.", "transcribed_text": [], "visible_text_count": 0, "neighbor_preserved": True})}

    from slavik_bot.db import Database
    db = Database(tmp_path / "budgets.db")
    await db.connect()
    try:
        pipe_b = ArtPipeline(Settings(db_path=tmp_path / "budgets.db", cliproxy_api_key="k"), db, CaptureLLM(), None)
        await pipe_b.run_prompt_master("cat", {"chat_id": -1, "allow_nsfw": 0}, "u", [])
        assert len(seen[-1]) <= 9998
        await pipe_b.run_prompt_master("cat", {"chat_id": -1, "allow_nsfw": 1}, "u", [])
        assert len(seen[-1]) <= 9998
        await pipe_b.run_prompt_master("cat", {"chat_id": -1, "allow_nsfw": 0}, "u", [], ref_images=[(img1, "image/png")])
        assert len(seen[-1]) <= 11100
        ps = ParentArtState(chat_id=-1, msg_id=1, cast=[{"id": "c1", "name": "Cat", "look": "gray"}])
        await pipe_b.run_prompt_master("edit cat", {"chat_id": -1, "allow_nsfw": 0}, "u", [], edit_mode=True, ref_images=[(img1, "image/png")], parent_state=ps)
        assert len(seen[-1]) <= 10700
        await pipe_b.visual_qa_check(img2, "image/png", "p", "gpt-6.1-terra", False, edit_mode=False, ref_images=[(img1, "image/png")])
        assert len(seen[-1]) <= 11600
        await pipe_b.visual_qa_check(img2, "image/png", "p", "gpt-6.1-terra", False, edit_mode=True, ref_images=[(img1, "image/png")])
        assert len(seen[-1]) <= 12400
    finally:
        await db.close()


def test_v22_compose_render_prompt_single_appearance_and_edit_clean():
    from slavik_bot.art_spec import compose_render_prompt

    cast = [
        {"id": "c1", "name": "Bulka", "refs": [1], "look": "blonde bun with green headset and boom mic", "doing": ""},
        {"id": "c2", "name": "Courier", "refs": [2], "look": "yellow raincoat", "doing": "sprinting on the left"},
    ]
    scene = "Scene, Medium & Mood: bright watercolor.\nScene & Acting: Bulka reacts while Courier delivers."
    out = compose_render_prompt(scene, cast, edit_mode=False)
    assert out.count("blonde bun with green headset and boom mic") == 1
    assert "- Bulka (Image 1): blonde bun with green headset and boom mic" in out
    assert "- Courier (Image 2): yellow raincoat; sprinting on the left" in out
    assert "[c1]" not in out and "GROUPS" not in out
    # Idempotent: calling twice never duplicates CAST
    assert compose_render_prompt(out, cast, edit_mode=False) == out
    # Edit mode strips CAST cleanly
    assert "CAST (" not in compose_render_prompt(out, cast, edit_mode=True)


@pytest.mark.asyncio
async def test_v22_first_plan_six_scenarios():
    import asyncio
    from slavik_bot.art_director import first_plan

    # 1. Primary succeeds fast -> secondary never starts
    started_1: list[str] = []
    async def fast_a():
        started_1.append("a"); return {"prompt": "A"}
    async def slow_b():
        started_1.append("b"); await asyncio.sleep(0.5); return {"prompt": "B"}
    w, p, log1 = await first_plan([("a", fast_a), ("b", slow_b)], after=0.2)
    assert (w, p) == ("a", {"prompt": "A"}) and started_1 == ["a"] and len(log1) == 2

    # 2. Primary silent past `after` -> secondary starts in parallel and wins, primary cancelled
    cancelled_2 = False
    async def hung_a():
        nonlocal cancelled_2
        try:
            await asyncio.sleep(5.0)
        except asyncio.CancelledError:
            cancelled_2 = True
            raise
    async def quick_b():
        await asyncio.sleep(0.02); return {"prompt": "B"}
    w, p, log2 = await first_plan([("a", hung_a), ("b", quick_b)], after=0.05)
    assert (w, p) == ("b", {"prompt": "B"}) and cancelled_2 is True and any(e[0] == "b" and e[1] == "plan" for e in log2)

    # 3. Primary raises -> secondary starts immediately without waiting `after`
    async def boom_a():
        raise RuntimeError("502")
    w, p, log3 = await first_plan([("a", boom_a), ("b", quick_b)], after=5.0)
    assert (w, p) == ("b", {"prompt": "B"}) and any(e[0] == "a" and e[1] == "RuntimeError" for e in log3)

    # 4. Primary returns empty/None -> secondary starts immediately and wins
    async def empty_a():
        return None
    w, p, log4 = await first_plan([("a", empty_a), ("b", quick_b)], after=5.0)
    assert (w, p) == ("b", {"prompt": "B"}) and any(e[0] == "a" and e[1] == "empty" for e in log4)

    # 5. Both fail -> returns ("", None, log)
    async def boom_b():
        return None
    w, p, log5 = await first_plan([("a", boom_a), ("b", boom_b)], after=0.05)
    assert (w, p) == ("", None) and len(log5) == 4

    # 6. Primary finishes right AFTER secondary started -> primary wins and secondary cancelled
    cancelled_6 = False
    async def late_a():
        await asyncio.sleep(0.08); return {"prompt": "A_late"}
    async def slower_b():
        nonlocal cancelled_6
        try:
            await asyncio.sleep(5.0)
        except asyncio.CancelledError:
            cancelled_6 = True
            raise
    w, p, _ = await first_plan([("a", late_a), ("b", slower_b)], after=0.03)
    assert (w, p) == ("a", {"prompt": "A_late"}) and cancelled_6 is True


@pytest.mark.asyncio
async def test_v22_at_least_count_not_critical_and_ref_details_flag(tmp_path):
    img = _png(3, size=(512, 512))

    # Case 1: "at least 20" with 32 guests -> minor director count diff passes cleanly
    class CountLLM:
        async def chat_complete(self, messages, **kw):
            return {"content": json.dumps({
                "ok": True, "severity": "minor", "problems": [], "transcribed_text": [], "visible_text_count": 0,
                "order_check": [{"want": "не меньше 20 гостей", "seen": "32 гостя за столом", "ok": True, "severity": "minor"}],
                "defects": [{"where": "background", "what": "32 гостя вместо 31 по плану режиссёра", "how_to_fix": "", "severity": "minor"}],
            })}

    pipe_c = ArtPipeline(Settings(db_path=tmp_path / "cnt.db", cliproxy_api_key="k"), None, CountLLM(), None)
    ok, _ = await pipe_c.visual_qa_check(img, "image/png", "feast", "gpt-6.1-terra", False)
    assert ok is True

    # Case 2: detached/missing ref_detail flags critical EVEN WHEN an unrelated minor defect is also present!
    class RefDetailLLM:
        async def chat_complete(self, messages, **kw):
            return {"content": json.dumps({
                "ok": True, "severity": "minor", "problems": [], "transcribed_text": [], "visible_text_count": 0,
                "ref_details": [{"ref": 1, "name": "Булка", "detail": "штанга микрофона на гарнитуре", "seen": "detached"}],
                "defects": [{"where": "bg", "what": "чуть темнее стена", "how_to_fix": "", "severity": "minor"}],
            })}

    pipe_r = ArtPipeline(Settings(db_path=tmp_path / "rd.db", cliproxy_api_key="k"), None, RefDetailLLM(), None)
    ok_r, hint_r = await pipe_r.visual_qa_check(img, "image/png", "bun", "gpt-6.1-terra", False)
    assert ok_r is False and "штанга микрофона" in hint_r and "висит отдельно" in hint_r


@pytest.mark.asyncio
async def test_v22_standing_cancels_prior_edit_requirement(pipe):
    """When director sets `standing: []` (e.g., red hat replaces blue hat), QA checklist must not re-require the cancelled blue hat,
    while full verbatim `chain_spec` stays intact in SQLite."""
    from slavik_bot.art_spec import ArtSpecV2
    await pipe.db.save_art_spec(
        chat_id=77, delivered_msg_id=88,
        spec=ArtSpecV2(job_id="old", cast=[{"id": "c1", "name": "Кот", "look": "blue hat"}], chain_spec=["надень синюю шляпу"]),
    )
    pipe._save_art_original_sync(77, 88, _png(4), "image/png")
    pipe.llm.plan = {
        "prompt": "Base Reference: Image 1.\nChange: Replace blue hat with red hat.",
        "cast": [{"id": "c1", "name": "Кот", "look": "red hat"}],
        "standing": [],
        "checklist": ["На коте красная шляпа"],
    }
    await draw(pipe, edit_mode=True, ref_msg_ids=[88])
    qa_user = "\n".join(p.get("text", "") for p in pipe.llm.seen["vision_art_qa"][0][-1]["content"] if p.get("type") == "text")
    assert "На коте красная шляпа" in qa_user
    assert "надень синюю шляпу" not in qa_user
    gen = await pipe.db.get_art_generation(77, 9001)
    assert "надень синюю шляпу" in gen["chain_spec"]


@pytest.mark.asyncio
async def test_v22_reference_crops_pixel_threshold_and_facts():
    """Small-area (<4%) crops with >=64px sides succeed, while tiny <64px crops are rejected with facts in plan['reference_crops']."""
    big = image_bytes(Image.new("RGB", (1500, 1000), "teal"))
    refs = art_pipeline._ArtRefs(
        images=[(big, "image/png")], slots=[1], entries=[dict(kind="file", slot=1, ref_id="g1")],
        labels=["Image #1"], gen_labels=["Image #1"], sources=["group.png"], context=[], gaps="", gaps_en="",
        loaded=[], unresolved=[], names=[], uids=[], requested_count=1,
    )
    # 150x120 px = 1.2% of frame area (<4%!), previously silently dropped — now allowed because min side >= 64px!
    plan_ok = {
        "cast": [{"id": "c1", "name": "MiniHero", "refs": [1]}],
        "crops": [{"slot": 1, "operation": "isolate_subject", "subject": "MiniHero", "reason": "group", "box": [0, 0, 100, 120]}],
    }
    assert await refs.apply_direction(plan_ok, edit_mode=False) == [1]
    assert plan_ok["reference_crops"][0]["applied"] is True and plan_ok["reference_crops"][0]["crop_size"][0] >= 64

    # 30x30 px (<64px) -> rejected cleanly with objective reason in plan["reference_crops"]
    refs2 = art_pipeline._ArtRefs(
        images=[(big, "image/png")], slots=[1], entries=[dict(kind="file", slot=1, ref_id="g2")],
        labels=["Image #1"], gen_labels=["Image #1"], sources=["group.png"], context=[], gaps="", gaps_en="",
        loaded=[], unresolved=[], names=[], uids=[], requested_count=1,
    )
    plan_tiny = {
        "cast": [{"id": "c1", "name": "Speck", "refs": [1]}],
        "crops": [{"slot": 1, "operation": "isolate_subject", "subject": "Speck", "reason": "group", "box": [0, 0, 20, 30]}],
    }
    assert await refs2.apply_direction(plan_tiny, edit_mode=False) == []
    assert plan_tiny["reference_crops"][0]["applied"] is False and plan_tiny["reference_crops"][0]["reason"].startswith("too_small_px:")


@pytest.mark.asyncio
async def test_v22_time_fact_and_moderation_slavik_choice(tmp_path):
    from slavik_bot.art_review import ask_slavik_about_art
    from slavik_bot.db import Database
    from slavik_bot.llm import ImageModelSafetyRefusal
    from unittest.mock import AsyncMock
    from types import SimpleNamespace as NS

    db = Database(tmp_path / "mod.db")
    await db.connect()
    await db.upsert_chat(-10099, "ModTest")
    try:
        # 1. Neutral elapsed time fact reaches Slavik on can_redo=True
        seen_rev: list[str] = []
        async def rev_cc(messages, **kw):
            seen_rev.append(messages[-1]["content"][0]["text"])
            return {"content": '{"do":"send","say":""}'}
        call = await ask_slavik_about_art(
            db=db, llm=NS(chat_complete=rev_cc), settings=Settings(),
            chat=await db.get_chat(-10099), author="Embro", order="feast", remark="minor",
            image_part=None, can_redo=True, elapsed_sec=190.4, soft_budget_sec=300,
        )
        assert call.available is True and "прошло 190 из 300 с" in seen_rev[0]

        # 2. ImageModelSafetyRefusal -> Slavik chooses `replan` -> director rebuilds once -> retry succeeds
        gen_calls = 0
        dir_prompts: list[str] = []
        class ModLLM:
            async def chat_complete(self, messages, **kw):
                sk = str(kw.get("session_key") or "")
                if sk == "prompt_master":
                    dir_prompts.append(str(messages[-1]["content"]))
                    return {"content": json.dumps({"prompt": f"Clean scene attempt {len(dir_prompts)}", "checklist": []})}
                if sk.startswith("art_mod_"):
                    assert "safety_filter_xyz" in messages[-1]["content"]
                    return {"content": '{"do":"replan","direction":"use playful cartoonish phrasing"}'}
                return {"content": json.dumps({"ok": True, "problems": [], "transcribed_text": [], "visible_text_count": 0})}
            async def generate_image(self, prompt, **kw):
                nonlocal gen_calls
                gen_calls += 1
                if gen_calls == 1:
                    raise ImageModelSafetyRefusal("safety_filter_xyz")
                return _png(7), "image/png"

        st = Settings(db_path=tmp_path / "mod.db", cliproxy_api_key="k")
        sender = NS(send_file_safe=AsyncMock(return_value=777), send_burst=AsyncMock(return_value=[778]))
        pipe_m = ArtPipeline(st, db, ModLLM(), sender)
        pipe_m._get_chat_roster = AsyncMock(return_value=[])
        pipe_m._archive_generated_to_chat_gallery = AsyncMock()
        await db.set_setting("art_concepts_enabled", "0")
        job = pipe_m.spawn_background_art(
            client=NS(get_me=AsyncMock(return_value=NS(id=1, username="slavik"))),
            chat=await db.get_chat(-10099), chat_id=-10099, reply_to_msg_id=10,
            user_id=7, user_name="Embro", raw_request="feast",
        )
        import asyncio
        await asyncio.gather(*list(pipe_m._tasks))
        assert job.status == "done" and gen_calls == 2 and len(dir_prompts) == 2
        assert "safety_filter_xyz" in dir_prompts[1] and "use playful cartoonish phrasing" in dir_prompts[1]
    finally:
        await db.close()


# ---- Wave v2.3 contract tests ----

@pytest.mark.asyncio
async def test_v23_numbered_findings_fix_ids_dismiss_intent_change_and_qa2_eval(tmp_path):
    """QA builds numbered findings (f1..fN); Slavik sees intent+staging+full findings, selects fix_ids/dismiss/intent_change;
    ONLY chosen fix_ids go to repair; intent_change & repair_targets reach QA #2."""
    from slavik_bot.db import Database
    from unittest.mock import AsyncMock
    from types import SimpleNamespace as NS
    import asyncio

    db = Database(tmp_path / "v23_find.db")
    await db.connect()
    await db.upsert_chat(-10077, "V23")
    seen_qa: list[str] = []
    seen_rev: list[str] = []
    painted: list[str] = []

    class V23LLM:
        async def chat_complete(self, messages, **kw):
            sk = str(kw.get("session_key") or "")
            u_txt = messages[-1]["content"]
            if isinstance(u_txt, list):
                u_txt = "\n".join(p.get("text", "") for p in u_txt if p.get("type") == "text")
            if sk == "prompt_master":
                return {"content": json.dumps({
                    "intent": "Смешная сценка с Гемини и ножом",
                    "staging": ["Panel 3: Гемини мажет масло"],
                    "prompt": "Scene, Medium & Mood: comic.",
                    "checklist": ["Гемини в панели 3"],
                })}
            if sk == "vision_art_qa":
                seen_qa.append(u_txt)
                if len(seen_qa) == 1:
                    return {"content": json.dumps({
                        "ok": False, "severity": "critical", "transcribed_text": [], "visible_text_count": 0,
                        "defects": [
                            {"where": "Panel 3, Gemini", "what": "нож висит в воздухе", "how_to_fix": "give Gemini a white gloved hand holding the butter knife", "severity": "critical"},
                            {"where": "Background", "what": "обои чуть темнее", "how_to_fix": "brighten wallpaper", "severity": "minor"},
                        ],
                    })}
                return {"content": json.dumps({
                    "ok": True, "severity": "none", "transcribed_text": [], "visible_text_count": 0, "neighbor_preserved": True,
                    "repair_eval": [{"id": "f1", "status": "fixed", "note": "white glove holds knife cleanly"}],
                    "regressions": [],
                })}
            if sk.startswith("art_call_"):
                seen_rev.append(u_txt)
                if len(seen_rev) == 1:
                    return {"content": json.dumps({
                        "do": "redo", "mode": "in_place", "fix_ids": ["f1"], "dismiss": ["f2"],
                        "intent_change": "в третьей панели у Гемини белая перчатка держит нож",
                        "fix": "white cartoon glove gripping butter knife",
                    })}
                return {"content": json.dumps({"do": "send", "say": "вот теперь огонь"})}
            raise AssertionError(sk)

        async def generate_image(self, prompt, **kw):
            painted.append(prompt)
            return (_png(1) if len(painted) == 1 else _png(1, patch=60)), "image/png"

    try:
        st = Settings(db_path=tmp_path / "v23_find.db", cliproxy_api_key="k")
        sender = NS(send_file_safe=AsyncMock(return_value=901), send_burst=AsyncMock(return_value=[902]))
        pipe_v = ArtPipeline(st, db, V23LLM(), sender)
        pipe_v._get_chat_roster = AsyncMock(return_value=[])
        pipe_v._archive_generated_to_chat_gallery = AsyncMock()
        await db.set_setting("art_concepts_enabled", "0")
        job = pipe_v.spawn_background_art(
            client=NS(get_me=AsyncMock(return_value=NS(id=1, username="slavik"))),
            chat=await db.get_chat(-10077), chat_id=-10077, reply_to_msg_id=1,
            user_id=7, user_name="Embro", raw_request="комикс с Гемини",
        )
        await asyncio.gather(*list(pipe_v._tasks))
        assert job.status == "done" and len(painted) == 2 and len(seen_rev) == 2
        # Slavik saw director intent, staging, and numbered findings WITHOUT imperative command
        assert "Смешная сценка с Гемини и ножом" in seen_rev[0]
        assert "Panel 3: Гемини мажет масло" in seen_rev[0]
        assert "f1 [critical]" in seen_rev[0] and "f2 [minor]" in seen_rev[0]
        assert "НЕ отправляй брак, выбирай redo" not in seen_rev[0]
        # Repair prompt received ONLY f1 (not dismissed f2!)
        assert "butter knife" in painted[1] and "brighten wallpaper" not in painted[1]
        # QA #2 received intent_change & f1 target, and post-repair Slavik saw repair_eval!
        assert "ПРИОРИТЕТНОЕ РЕШЕНИЕ СЛАВИКА" in seen_qa[1] and "белая перчатка держит нож" in seen_qa[1]
        assert "ЦЕЛЕВЫЕ НАХОДКИ РЕМОНТА" in seen_qa[1] and "f1" in seen_qa[1]
        assert "f1: fixed" in seen_rev[1]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_v23_always_show_slavik_even_when_qa_passes_and_can_catch_missed_defect(tmp_path):
    """Embro Decision #6: Slavik ALWAYS inspects ready picture before sending, even when QA returns ok=True."""
    from slavik_bot.db import Database
    from unittest.mock import AsyncMock
    from types import SimpleNamespace as NS
    import asyncio

    db = Database(tmp_path / "v23_always.db")
    await db.connect()
    await db.upsert_chat(-10078, "V23Always")
    rev_calls = 0
    gen_calls = 0

    class CatchMissedLLM:
        async def chat_complete(self, messages, **kw):
            nonlocal rev_calls
            sk = str(kw.get("session_key") or "")
            if sk == "prompt_master":
                return {"content": json.dumps({"prompt": "Bulka scene", "checklist": []})}
            if sk == "vision_art_qa":
                return {"content": json.dumps({"ok": True, "severity": "none", "problems": [], "transcribed_text": [], "visible_text_count": 0, "neighbor_preserved": True})}
            if sk.startswith("art_call_"):
                rev_calls += 1
                if rev_calls == 1:
                    # QA said OK, but Slavik spotted a missing mic boom and triggers repair!
                    return {"content": json.dumps({"do": "redo", "mode": "in_place", "fix": "attach curved boom mic to green headset"})}
                return {"content": json.dumps({"do": "send", "say": "починил микрофон"})}
            raise AssertionError(sk)

        async def generate_image(self, prompt, **kw):
            nonlocal gen_calls
            gen_calls += 1
            return (_png(2) if gen_calls == 1 else _png(2, patch=80)), "image/png"

    try:
        st = Settings(db_path=tmp_path / "v23_always.db", cliproxy_api_key="k")
        sender = NS(send_file_safe=AsyncMock(return_value=905), send_burst=AsyncMock(return_value=[906]))
        pipe_a = ArtPipeline(st, db, CatchMissedLLM(), sender)
        pipe_a._get_chat_roster = AsyncMock(return_value=[])
        pipe_a._archive_generated_to_chat_gallery = AsyncMock()
        await db.set_setting("art_concepts_enabled", "0")
        job = pipe_a.spawn_background_art(
            client=NS(get_me=AsyncMock(return_value=NS(id=1, username="slavik"))),
            chat=await db.get_chat(-10078), chat_id=-10078, reply_to_msg_id=1,
            user_id=7, user_name="Embro", raw_request="Булка с микрофоном",
        )
        await asyncio.gather(*list(pipe_a._tasks))
        assert job.status == "done" and rev_calls == 2 and gen_calls == 2
        assert "починил микрофон" in (sender.send_file_safe.await_args.kwargs.get("caption") or "")
    finally:
        await db.close()


def test_v23_take_zones_splices_only_chosen_zone_with_zero_outside_shift():
    import numpy as np
    from slavik_bot.art_qa_regions import take_zones

    base = Image.new("RGB", (400, 400), (70, 90, 110))
    rep = Image.new("RGB", (400, 400), (75, 95, 115))  # slight global shift + two distinct edits A and B
    dr = ImageDraw.Draw(rep)
    dr.rectangle((40, 40, 120, 120), fill=(240, 40, 40))    # Zone A (wanted fix)
    dr.rectangle((280, 280, 360, 360), fill=(40, 240, 40))  # Zone B (unwanted glue-on arms!)
    b_raw, r_raw = image_bytes(base), image_bytes(rep)
    zones = [
        {"id": "A", "box": [0.1, 0.1, 0.3, 0.3], "share": 0.5},
        {"id": "B", "box": [0.7, 0.7, 0.9, 0.9], "share": 0.5},
    ]
    out_raw, mime, used = take_zones(b_raw, r_raw, zones, ["A"])
    assert mime == "image/png" and used == ["A"]
    out_arr = np.asarray(Image.open(io.BytesIO(out_raw)).convert("RGB"))
    base_arr = np.asarray(base)
    # Inside Zone A changed to red
    assert out_arr[80, 80, 0] > 200 and out_arr[80, 80, 1] < 60
    # Inside Zone B (and everywhere outside Zone A + pad) is pixel-exact identical to `first` (shift == 0.0)!
    assert np.array_equal(out_arr[200:, 200:], base_arr[200:, 200:])


@pytest.mark.asyncio
async def test_v23_small_crop_box_allowed_for_local_composite_blocked_for_crop_mode(tmp_path):
    from slavik_bot.art_review import ask_slavik_about_art
    from slavik_bot.db import Database
    from types import SimpleNamespace as NS

    db = Database(tmp_path / "cbox.db")
    await db.connect()
    await db.upsert_chat(-10079, "CropBox")
    try:
        chat = await db.get_chat(-10079)
        small_box = [0.40, 0.40, 0.55, 0.55]  # 2.25% of frame (hand / emblem)
        # 1) in_place + local_composite accepts small box (<25% area!)
        async def cc_local(*_a, **_kw):
            return {"content": json.dumps({"do": "redo", "mode": "in_place", "local_composite": True, "crop_box": small_box, "fix": "fix hand"})}
        call_local = await ask_slavik_about_art(
            db=db, llm=NS(chat_complete=cc_local), settings=Settings(), chat=chat,
            author="u", order="o", remark="bad hand", image_part=None, can_redo=True,
        )
        assert call_local.redo and call_local.local_composite and call_local.crop_box == tuple(small_box)

        # 2) crop mode still enforces >=25% area guard
        async def cc_crop(*_a, **_kw):
            return {"content": json.dumps({"do": "redo", "mode": "crop", "crop_box": small_box, "fix": "trim"})}
        call_crop = await ask_slavik_about_art(
            db=db, llm=NS(chat_complete=cc_crop), settings=Settings(), chat=chat,
            author="u", order="o", remark="border", image_part=None, can_redo=True,
        )
        assert call_crop.crop_box is None and call_crop.repair_mode != "crop"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_v23_small_ref_upscaled_to_768px_with_size_note(tmp_path):
    from slavik_bot.art_base import prepare_small_ref_for_vision
    from slavik_bot.art_director import _director_parts

    tiny = image_bytes(Image.new("RGB", (302, 125), "green"))
    up_raw, up_mime, note = prepare_small_ref_for_vision(tiny, "image/png")
    assert up_mime == "image/png" and "302×125" in note and "768×318" in note
    with Image.open(io.BytesIO(up_raw)) as im:
        assert im.size == (768, 318)

    # Normal >=512px ref stays untouched
    big = image_bytes(Image.new("RGB", (600, 600), "blue"))
    raw2, _, note2 = prepare_small_ref_for_vision(big, "image/png")
    assert raw2 == big and note2 == ""

    # Director parts include size note and pass upscaled bytes
    seen_sizes: list[tuple[int, int]] = []
    def fake_enc(raw, mime, max_side=1280, quality=86):
        with Image.open(io.BytesIO(raw)) as im:
            seen_sizes.append(im.size)
        return {"type": "image_url", "image_url": {"url": "data:image/png;base64,x"}}
    parts = await _director_parts(fake_enc, [(tiny, "image/png")], ["Image #1: Bulka"], [{"slot": 1}], False)
    assert "302×125" in parts[0]["text"] and seen_sizes == [(768, 318)]


def test_v23_grid2x3_avatar_board_supports_up_to_96_refs():
    from slavik_bot.reference_plan import CapacityExceeded, LogicalRef, ReferencePlan, image_profile

    gpt = image_profile("gateway", "gpt-image-2.6")
    muse = image_profile("muse", "muse/image")
    sample = image_bytes(Image.new("RGB", (128, 128), "purple"))

    # 72 and 96 refs fit cleanly in <= 16 inputs on high-res gpt-image-2.6 via 2x3 boards
    for count in (72, 96):
        rp = ReferencePlan([LogicalRef("avatar", sample, "image/png", f"U{i}") for i in range(count)])
        slots = rp.layout(gpt)
        assert len(slots) <= 16 and sum(len(s) for s in slots) == count
        imgs, prm, meta = rp.render(gpt, "Feast with Image #1 and Image #72.")
        assert len(imgs) == len(slots) and meta["logical_refs_submitted"] == count
        for b in meta["boards"]:
            assert b["width"] <= 2048 and b["height"] <= 2048

    # 91 edit refs (1 base + 90 avatars) also fit cleanly in 16 slots
    edit_items = [LogicalRef("edit_base", sample, "image/png", "base")] + [
        LogicalRef("avatar", sample, "image/png", f"U{i}") for i in range(90)
    ]
    e_slots = ReferencePlan(edit_items, edit_mode=True).layout(gpt)
    assert len(e_slots) == 16 and e_slots[0] == (0,)

    # >96 refs still raise CapacityExceeded, and non-high-res muse/image stays capped at 12
    with pytest.raises(CapacityExceeded):
        ReferencePlan([LogicalRef("avatar", sample, "image/png", f"U{i}") for i in range(97)]).layout(gpt)
    with pytest.raises(CapacityExceeded):
        ReferencePlan([LogicalRef("avatar", sample, "image/png", f"U{i}") for i in range(24)]).layout(muse)


