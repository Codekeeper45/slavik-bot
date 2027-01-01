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
