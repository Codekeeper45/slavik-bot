"""Regression tests for Master Plan v2 post-audit fixes:
1. edit_mode prompts NEVER append GROUPS/CAST database dumps (keeping delta prompts lean while preserving spec.cast in SQLite).
2. verify_cast_continuity ignores non-cast prop targets ('server_emblem') and unstructured legacy prose notes ('Spherical ornament characters...') without polluting checklist.
3. Multi-crop isolation labels resolve character names and explicitly forbid freezing static facial expressions across comic panels.
4. Visual QA 2.1 Phase B skips redundant calls when Phase A already failed critically on single-frame scenes, auto-zooms multi-panel comics, and QA #2 receives full scene_prompt + repair brief.
"""
from __future__ import annotations

import io
import json
from types import SimpleNamespace as NS

import pytest
from PIL import Image

from slavik_bot import art_pipeline
from slavik_bot.art_pipeline import ArtPipeline
from slavik_bot.art_spec import ParentArtState, record_cast_continuity, verify_cast_continuity
from slavik_bot.config import Settings
from test_art_10of10_wave1 import draw, image_bytes, pipe
from test_opus56_art_excellence import _png


def test_cast_continuity_ignores_prop_targets_and_unstructured_legacy_notes():
    # Case A: edit_cover — modifying non-cast prop 'server_emblem' must NOT mark Slavik/Zeus cast continuity inconsistent!
    parent_cover = [dict(id="Slavik", name="Slavik"), dict(id="Zeus", name="Zeus")]
    new_cover = [dict(id="Slavik", name="Slavik"), dict(id="Zeus", name="Zeus")]
    changes_cover = [
        dict(operation="modify", target_ids=["server_emblem"], description="Replace whale+crown with pink bow"),
        dict(operation="preserve", target_ids=["Slavik", "Zeus"]),
    ]
    facts_cover = verify_cast_continuity(parent_cover, new_cover, changes_cover)
    assert facts_cover["consistent"] is True
    assert facts_cover["missing_preserved_names"] == []
    assert facts_cover["non_cast_targets"] == ["server_emblem"]

    plan_cover = {"cast": new_cover, "changes": changes_cover, "checklist": ["Кит и корона удалены целиком"]}
    record_cast_continuity(plan_cover, ParentArtState(cast=parent_cover))
    assert plan_cover["cast_continuity"]["consistent"] is True
    # Clean continuity must NOT pollute Visual QA checklist with raw JSON!
    assert plan_cover["checklist"] == ["Кит и корона удалены целиком"]

    # Case B: nds_tree_add4 — legacy parent CAST had unstructured summary sentences without 'Name:' or id
    legacy_tree_parent = [
        "Spherical ornament characters from the references",
        "A large lush Christmas tree taking up the frame, glowing fairy lights, glass baubles, pine needles",
    ]
    new_tree_cast = [dict(id=f"c{i}", name=f"Ornament {i}") for i in range(1, 16)]
    changes_tree = [dict(operation="add", target_ids=["c12", "c13", "c14", "c15"])]
    facts_tree = verify_cast_continuity(legacy_tree_parent, new_tree_cast, changes_tree)
    assert facts_tree["consistent"] is True
    assert facts_tree["missing_preserved_names"] == []
    assert len(facts_tree["unstructured_parent_notes"]) == 2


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
    # Yet full structured cast & groups ARE preserved in SQLite art_specs!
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


@pytest.mark.asyncio
async def test_phase2_skips_already_critical_single_frame_and_auto_zooms_clean_comic(tmp_path):
    buf = io.BytesIO()
    Image.new("RGBA", (800, 600), (80, 120, 160, 255)).save(buf, format="PNG")
    img = buf.getvalue()

    # 1) Single-frame scene that ALREADY failed critically in Phase A -> must NOT waste a Phase B call
    calls_crit = []

    class CritLLM:
        async def chat_complete(self, messages, **kw):
            calls_crit.append(kw.get("session_key"))
            return {"content": json.dumps({
                "ok": False, "severity": "critical", "problems": ["extra arm"],
                "transcribed_text": [], "visible_text_count": 0,
                "defects": [{"where": "TR", "what": "третья рука", "how_to_fix": "two arms only", "severity": "critical"}],
                "inspect_regions": [{"label": "arm", "box": [0.5, 0.1, 0.9, 0.6]}],
            })}

    pipe_crit = ArtPipeline(Settings(db_path=tmp_path / "c1.db", cliproxy_api_key="k"), None, CritLLM(), None)
    ok1, _ = await pipe_crit.visual_qa_check(img, "image/png", "scene", "gpt-6.1-terra", False)
    assert ok1 is False
    assert calls_crit == ["vision_art_qa"]

    # 2) Multi-panel comic marked clean in Phase A without explicit inspect_regions -> Phase B auto-zooms panels!
    calls_comic = []

    class ComicLLM:
        async def chat_complete(self, messages, **kw):
            sk = kw.get("session_key")
            calls_comic.append(sk)
            if sk == "vision_art_qa":
                return {"content": json.dumps({
                    "ok": True, "severity": "none", "problems": [],
                    "transcribed_text": ["Завтрак готов"], "visible_text_count": 1,
                    "observed_panels": [
                        {"panel_id": "p1", "box": [0.0, 0.0, 0.33, 1.0], "status": "clean", "note": "p1"},
                        {"panel_id": "p2", "box": [0.33, 0.0, 0.66, 1.0], "status": "clean", "note": "p2"},
                        {"panel_id": "p3", "box": [0.66, 0.0, 1.0, 1.0], "status": "clean", "note": "p3"},
                    ],
                    "inspect_regions": [],
                })}
            return {"content": json.dumps({"anatomy_observations": [], "defects": [], "notes": []})}

    pipe_comic = ArtPipeline(Settings(db_path=tmp_path / "c2.db", cliproxy_api_key="k"), None, ComicLLM(), None)
    ok2, _ = await pipe_comic.visual_qa_check(img, "image/png", "3-panel comic", "gpt-6.1-terra", False)
    assert ok2 is True
    assert calls_comic == ["vision_art_qa", "vision_art_qa_phase2"]
