"""Wave 3 tests: Visual QA 2.0 (Phase B full-res zoom, CastAudit, ImageDiff micro-edits, BEFORE/AFTER ROI),
constitutional removal of semantic regexes, surgical local compositing, and post-slice WebP sticker QA."""
from __future__ import annotations

import io
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from PIL import Image, ImageDraw

from slavik_bot import art_review
from slavik_bot.art_base import _build_qa_repair_prompt
from slavik_bot.art_diff import compute_image_diff
from slavik_bot.art_pipeline import ArtPipeline
from slavik_bot.art_qa_regions import (
    build_before_after_roi_crop,
    composite_local_edit,
    crop_fullres_regions,
    inspect_sliced_stickers,
)
from slavik_bot.config import Settings
from slavik_bot.db import Database


def _png_bytes(size=(512, 512), bg=(60, 100, 150), patch_box=None, patch_color=(240, 220, 40)) -> bytes:
    im = Image.new("RGBA", size, (*bg, 255))
    dr = ImageDraw.Draw(im)
    for x in range(0, size[0], 32):
        dr.line((x, 0, x, size[1]), fill=(45, 75, 115, 255), width=2)
    if patch_box:
        dr.rectangle(patch_box, fill=(*patch_color, 255))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def _webp_sticker(size=(512, 512), rect=(90, 90, 420, 420), bleed_edge=False) -> bytes:
    im = Image.new("RGBA", size, (0, 0, 0, 0))
    dr = ImageDraw.Draw(im)
    dr.ellipse(rect, fill=(220, 140, 80, 255), outline=(20, 20, 20, 255), width=6)
    if bleed_edge:
        # Stray cropped piece of a neighbor sticker touching right border (like Sharys #20202)
        dr.rectangle((504, 180, 511, 310), fill=(120, 50, 200, 255))
    buf = io.BytesIO()
    im.save(buf, format="WEBP")
    return buf.getvalue()


def _texts(content) -> str:
    return content if isinstance(content, str) else "\n".join(c.get("text", "") for c in content if c.get("type") == "text")


def _images(content) -> int:
    return 0 if isinstance(content, str) else sum(c.get("type") == "image_url" for c in content)


@pytest.mark.asyncio
async def test_micro_edit_bypasses_false_noop_and_attaches_before_after_roi(tmp_path):
    """A localized micro-edit (~0.3% global pixels, e.g. removing moustache or 1 letter) MUST NOT fail as NOOP_EDIT
    before LLM QA; instead LLM QA receives ImageDiff facts + a BEFORE|AFTER ROI comparison image."""
    base = _png_bytes((512, 512))
    # Tiny 24x24 localized edit (~0.22% of 512x512 — old 256x256 mean_diff<2.2 & changed<1.2% would false-fail!)
    edited = _png_bytes((512, 512), patch_box=(220, 140, 244, 164), patch_color=(250, 30, 30))

    seen_calls = []

    class FakeLLM:
        async def chat_complete(self, messages, **kw):
            seen_calls.append((kw.get("session_key"), messages))
            return {"content": json.dumps({
                "ok": True, "severity": "none", "problems": [], "neighbor_preserved": True,
                "transcribed_text": [], "visible_text_count": 0,
                "order_check": [{"want": "убрать усы", "seen": "усы убраны", "ok": True, "severity": "critical"}],
            })}

    st = Settings(db_path=tmp_path / "micro.db", cliproxy_api_key="k")
    pipe = ArtPipeline(st, None, FakeLLM(), None)
    report = {}
    ok, hint = await pipe.visual_qa_check(
        edited, "image/png", "Change: remove moustache", "gpt-6.1-terra", False,
        raw_request="убери усы", ref_images=[(base, "image/png")], edit_mode=True,
        report_out=report,
    )
    assert ok is True and hint == ""
    assert len(seen_calls) == 1
    user_content = seen_calls[0][1][-1]["content"]
    txt = _texts(user_content)
    assert "Сравнение с исходником (измерение" in txt
    assert "УВЕЛИЧЕННОЕ СРАВНЕНИЕ ДО/ПОСЛЕ" in txt
    assert report["diff_metrics"]["exact_pixel_match"] is False
    assert report["diff_metrics"]["peak_tile_diff"] > 5.0


@pytest.mark.asyncio
async def test_visual_qa_phase2_fullres_panel_zoom_catches_comic_leg_defect(tmp_path):
    """Balanced 2-step Visual QA 2.0: when Phase A marks comic panel 3 uncertain with box,
    Phase B extracts full-res native crop and merges confirmed critical leg defect."""
    comic = _png_bytes((1024, 1024), patch_box=(20, 520, 490, 1000))
    sessions = []

    class FakeLLM:
        async def chat_complete(self, messages, **kw):
            sk = kw.get("session_key")
            sessions.append((sk, messages))
            if sk == "vision_art_qa":
                return {"content": json.dumps({
                    "ok": True, "severity": "none", "problems": [],
                    "transcribed_text": [], "visible_text_count": 0,
                    "observed_panels": [
                        {"panel_id": "p1", "box": [0.0, 0.0, 0.5, 0.5], "status": "clean", "note": "ok"},
                        {"panel_id": "p3", "box": [0.0, 0.5, 0.5, 1.0], "status": "uncertain", "note": "check Riya legs"},
                    ],
                    "inspect_regions": [{"label": "panel 3 legs", "box": [0.0, 0.5, 0.5, 1.0]}],
                })}
            assert sk == "vision_art_qa_phase2"
            return {"content": json.dumps({
                "anatomy_observations": [{"region": "panel 3 Riya legs", "visible": "detached boot", "assessment": "defect"}],
                "defects": [{
                    "where": "BL panel 3 Riya legs",
                    "what": "Оторванный сапог у Рии в третьей панели",
                    "how_to_fix": "Connect both legs naturally from hips to boots in panel 3",
                    "severity": "critical",
                }],
            })}

    pipe = ArtPipeline(Settings(db_path=tmp_path / "p2.db", cliproxy_api_key="k"), None, FakeLLM(), None)
    report = {}
    ok, hint = await pipe.visual_qa_check(
        comic, "image/png", "4-panel comic", "gpt-6.1-terra", False,
        raw_request="комикс 4 панели", report_out=report, enable_phase2=True,
    )
    assert [s[0] for s in sessions] == ["vision_art_qa", "vision_art_qa_phase2"]
    assert ok is False
    assert "Оторванный сапог" in hint and "Connect both legs naturally" in hint
    assert "phase2" in report and len(report["phase2"]["regions"]) >= 1
    assert _images(sessions[1][1][-1]["content"]) >= 1


@pytest.mark.asyncio
async def test_visual_qa_cast_audit_catches_unintended_duplicate_toaster(tmp_path):
    """CastAudit duplicates (e.g. two turquoise Toasters in feast) automatically fail QA with repair fix."""
    img = _png_bytes((512, 512))

    class FakeLLM:
        async def chat_complete(self, messages, **kw):
            return {"content": json.dumps({
                "ok": True, "severity": "none", "problems": [],
                "transcribed_text": [], "visible_text_count": 0,
                "cast_audit": {"expected_count": 31, "observed_count": 31, "missing": [], "duplicates": ["Toaster"], "uncertain": []},
            })}

    pipe = ArtPipeline(Settings(db_path=tmp_path / "ca.db", cliproxy_api_key="k"), None, FakeLLM(), None)
    ok, hint = await pipe.visual_qa_check(
        img, "image/png", "banquet", "gpt-6.1-terra", False,
        art_spec={"cast": [f"Hero {i}" for i in range(31)]},
    )
    assert ok is False
    assert "Toaster" in hint and "дубликаты" in hint


def test_surgical_local_composite_preserves_outside_pixels_mathematically():
    """Explicit local_composite preserves 100.0% of pixels outside edit_box while applying the inner patch."""
    base = _png_bytes((400, 400), bg=(50, 90, 140))
    # Simulate a drifted generator output that changed both inside AND outside the box!
    drifted_edit = _png_bytes((400, 400), bg=(200, 30, 30), patch_box=(100, 100, 200, 200), patch_color=(20, 240, 80))
    box = [0.25, 0.25, 0.50, 0.50]

    before_comp = compute_image_diff(drifted_edit, base, target_box=box)
    assert before_comp.outside_changed_pct > 90.0

    comp_bytes, mime, meta = composite_local_edit(base, drifted_edit, edit_box=box, feather_px=6)
    assert mime == "image/png" and meta["composited"] is True
    after_comp = compute_image_diff(comp_bytes, base, target_box=box)
    assert after_comp.outside_changed_pct == 0.0
    assert after_comp.inside_changed_pct > 90.0


def test_inspect_sliced_stickers_detects_edge_bleed_and_builds_contact_sheet():
    clean = _webp_sticker(bleed_edge=False)
    bleed = _webp_sticker(bleed_edge=True)
    receipts, sheet_png = inspect_sliced_stickers([clean, bleed])
    assert len(receipts) == 2 and sheet_png is not None
    assert receipts[0]["ok_decode"] is True and receipts[0]["edge_contacts"] == []
    assert receipts[1]["ok_decode"] is True and "right" in receipts[1]["edge_contacts"]
    with Image.open(io.BytesIO(sheet_png)) as sh:
        assert sh.width >= 600 and sh.height >= 300


@pytest.mark.asyncio
async def test_art_review_supports_local_composite_and_zero_regex_censorship(tmp_path):
    db = Database(tmp_path / "rev3.db")
    await db.connect()
    try:
        mock_llm = NS(chat_complete=AsyncMock(return_value={
            "content": json.dumps({
                "do": "redo", "mode": "in_place", "local_composite": True,
                "crop_box": [0.2, 0.2, 0.6, 0.6],
                "fix": "Clean up the emblem cleanly",
                "repose_targets": ["right wrist"],
                "preserve_ids": ["hero_face", "can_typography"],
            })
        }))
        call = await art_review.ask_slavik_about_art(
            db=db, llm=mock_llm, settings=Settings(), chat={"chat_id": -1001, "allow_nsfw": 0},
            author="Embro", order="поправь эмблему", remark="кривая эмблема || FIX: Redraw emblem",
            image_part=None, can_redo=True,
            diff_metrics={"comparable": True, "global_changed_pct": 1.4, "peak_tile_diff": 38.0, "outside_changed_pct": 0.2},
        )
        assert call.redo is True and call.local_composite is True
        assert call.repose_targets == ("right wrist",)
        assert call.preserve_ids == ("hero_face", "can_typography")
        prompt_sent = _texts(mock_llm.chat_complete.await_args.args[0][-1]["content"])
        assert "Факты правок" in prompt_sent or "Сравнение" in prompt_sent or "сдвиг" in prompt_sent or "ImageDiff" in prompt_sent or "peak_tile" in prompt_sent or "измен" in prompt_sent

        prm = _build_qa_repair_prompt(
            "ignored scene", call.fix, in_place=True,
            repose_targets=call.repose_targets, preserve_ids=call.preserve_ids,
        )
        assert "Repose freely" in prm and "right wrist" in prm
        assert "hero_face, can_typography" in prm
    finally:
        await db.close()


def test_crop_fullres_regions_and_before_after_helpers():
    base = _png_bytes((600, 600))
    after = _png_bytes((600, 600), patch_box=(300, 300, 420, 420))
    crops = crop_fullres_regions(after, [{"label": "panel 4", "box": [500, 500, 1000, 1000]}])
    assert len(crops) == 1 and "panel 4" in crops[0][0]
    roi = build_before_after_roi_crop(after, base, [0.5, 0.5, 0.7, 0.7])
    assert roi is not None and "ДО/ПОСЛЕ" in roi[0]
