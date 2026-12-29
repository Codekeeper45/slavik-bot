"""Tests for v37.0: Supercharged Visual QA (2x2 quadrant grid, localized defects, medium reasoning)
and Muse Image 2 (`/v1/images/edits`) surgical repair with automatic NOOP/error fallback."""
from __future__ import annotations

import asyncio
import base64
import io
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from PIL import Image, ImageDraw

from slavik_bot.art_pipeline import (
    ArtPipeline,
    _build_muse_repair_prompt,
    _build_qa_quadrant_grid,
    _build_qa_zoom_crops,
)
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.llm import (
    MUSE_IMAGE_SPEC,
    ImageModelSafetyRefusal,
    LLMClient,
    _infer_aspect_ratio_from_bytes,
)

CID = -100370001


def _png_bytes(w: int, h: int, color: tuple[int, int, int] = (70, 110, 150)) -> bytes:
    im = Image.new("RGB", (w, h), color)
    dr = ImageDraw.Draw(im)
    dr.rectangle((w // 6, h // 6, w - w // 6, h - h // 6), fill=(210, 140, 80))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def test_quadrant_grid_and_aspect_ratio_inference():
    # Legacy _build_qa_zoom_crops keeps returning [] on 1:1 and 4:3
    sq_1024 = _png_bytes(1024, 1024)
    assert _build_qa_zoom_crops(sq_1024) == []
    quad = _build_qa_quadrant_grid(sq_1024)
    assert quad is not None
    lbl, raw_q, mime_q = quad
    assert "[TL]" in lbl and "[BR]" in lbl and mime_q == "image/jpeg"
    with Image.open(io.BytesIO(raw_q)) as qim:
        assert max(qim.size) <= 1300 and min(qim.size) >= 600

    # Small 512x512 fixture stays without quadrant grid (preserves v36.5 payload sizing test)
    assert _build_qa_quadrant_grid(_png_bytes(512, 512)) is None
    # Wide and tall images already get 2-crop zoom, so quadrant grid returns None
    assert _build_qa_quadrant_grid(_png_bytes(1536, 896)) is None
    assert _build_qa_quadrant_grid(_png_bytes(768, 1344)) is None
    # 4:3 (1024x768) gets quadrant grid!
    assert _build_qa_quadrant_grid(_png_bytes(1024, 768)) is not None

    assert _infer_aspect_ratio_from_bytes(_png_bytes(1536, 864)) == "16:9"
    assert _infer_aspect_ratio_from_bytes(_png_bytes(1536, 1024)) == "3:2"
    assert _infer_aspect_ratio_from_bytes(_png_bytes(1024, 1024)) == "1:1"
    assert _infer_aspect_ratio_from_bytes(_png_bytes(768, 1024)) == "3:4"


@pytest.mark.asyncio
async def test_visual_qa_quadrant_grid_effort_and_localized_defects(tmp_path: Path):
    db = Database(tmp_path / "v370_qa.db")
    await db.connect()
    try:
        seen_calls: list[dict] = []

        class _LLM:
            async def chat_complete(self, messages, **kw):
                parts = messages[-1]["content"]
                img_count = sum(1 for p in parts if isinstance(p, dict) and p.get("type") == "image_url")
                seen_calls.append({"effort": kw.get("reasoning_effort"), "img_count": img_count})
                return {
                    "content": json.dumps({
                        "visible_text_count": 0,
                        "transcribed_text": [],
                        "neighbor_preserved": True,
                        "anatomy_observations": [
                            {"region": "boy raised hand", "visible": "4 fingers", "assessment": "defect"},
                        ],
                        "defects": [
                            {
                                "where": "[TR] верх-право, поднятая левая кисть парня",
                                "what": "только 4 пальца вместо 5",
                                "how_to_fix": "top-right boy outstretched left hand shows five distinct natural fingers (thumb plus four fingers)",
                                "severity": "critical",
                            },
                            {
                                "where": "[BR] низ-право, рыжий кот",
                                "what": "только 3 лапы (не хватает второй передней)",
                                "how_to_fix": "bottom-right ginger cat stands on two hind legs with both front paws clearly gripping the trousers",
                                "severity": "critical",
                            },
                        ],
                        "ok": True,  # Even if model mistakenly says ok=True, critical defects MUST force ok=False!
                        "severity": "none",
                        "problems": [],
                        "missing_people": [],
                        "unverified_resemblance": [],
                        "repair_hint": "",
                    })
                }

        pipe = ArtPipeline(Settings(db_path=tmp_path / "v370_qa.db"), db, _LLM(), None)  # type: ignore[arg-type]
        ok, hint = await pipe.visual_qa_check(
            _png_bytes(1024, 1024), "image/png", "rooftop cat scene", "gpt-6.1-terra", False,
        )
        assert ok is False
        assert seen_calls[0]["effort"] == "medium"
        assert seen_calls[0]["img_count"] == 2  # Full image + 2x2 quadrant zoom sheet
        assert "[TR: верх-право, поднятая левая кисть парня]" in hint and "[[TR]" not in hint and "4 пальца" in hint
        assert "[BR: низ-право, рыжий кот]" in hint and "[[BR]" not in hint and "3 лапы" in hint
        assert "|| FIX:" in hint and "five distinct natural fingers" in hint

        # Sticker skips quadrant grid and stays on low effort when no refs/edit
        ok_st, _ = await pipe.visual_qa_check(
            _png_bytes(1024, 1024), "image/png", "sticker", "gpt-6.1-terra", False, is_sticker=True,
        )
        assert ok_st is False  # defects still parsed
        assert seen_calls[1]["effort"] == "low"
        assert seen_calls[1]["img_count"] == 1
    finally:
        await db.close()


def test_build_muse_repair_prompt_strips_meta_verbs_and_caps_refs():
    prm = _build_muse_repair_prompt(
        "Hero from Image #1 talks to mage from Image #3 and dragon from Image #4.",
        "IN-PLACE TARGETED REPAIR: 1) [[TR] Парень, кисть] Fix and redraw boy hand with 5 fingers || FIX: 1) [[TR] Парень, кисть] Replace the 4-finger hand with five distinct natural fingers",
        ref_labels=["Ref #1 Hero", "Ref #2 Background", "Ref #3 Mage", "Ref #4 Dragon"],
    )
    low = prm.lower()
    assert "in-place targeted repair" not in low
    assert "redraw" not in low
    assert "replace" not in low
    assert "reference guide" not in low
    assert "[[" not in prm and "Парень" not in prm
    assert "five distinct natural fingers" in low
    assert "reference #2" in prm and "reference #4" in prm
    assert "omitted reference" in prm  # Image #4 exceeded MUSE_IMAGE_MAX_REFS=4 (draft + 3 refs)
    assert "reference #5" not in prm


@pytest.mark.asyncio
async def test_muse_edit_mode_uses_images_edits_and_retries_text_only(tmp_path: Path):
    png_wide = _png_bytes(1536, 1024, (50, 90, 140))
    png_out = _png_bytes(1536, 1024, (140, 90, 50))
    calls: list[dict] = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append({"url": str(req.url), "ct": req.headers.get("content-type", ""), "body": req.content})
        if len(calls) == 1:
            # Benign chat-layer text-only slip MUST retry (not raise ImageModelSafetyRefusal!)
            return httpx.Response(
                502,
                json={"error": {"message": "upstream replied with text only: Fixing that hand while keeping the rooftop intact."}},
            )
        return httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(png_out).decode()}]})

    s = Settings(
        db_path=tmp_path / "m.db",
        cache_dir=tmp_path / "c",
        owner_id=1,
        muse_image_base_url="http://muse.test/v1",
        muse_image_api_key="m2a-test",
    )
    llm = LLMClient(s)
    await llm._http.aclose()
    llm._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        refs = [(png_wide, "image/png")] * 6
        out_raw, out_mime = await llm.generate_image(
            "Illustration matching Image #1: five fingers on boy hand",
            ref_images=refs,
            model=MUSE_IMAGE_SPEC,
            aspect_ratio="auto",
            edit_mode=True,
        )
        assert out_raw == png_out and out_mime == "image/png"
        assert len(calls) == 2
        assert calls[0]["url"] == "http://muse.test/v1/images/edits"
        assert "multipart/form-data" in calls[0]["ct"]
        # Inferred 3:2 aspect ratio from 1536x1024 base image!
        assert b"3:2" in calls[0]["body"]
        # Capped at 4 refs max (ref_1..ref_4, no ref_5)
        assert b"ref_4." in calls[0]["body"] and b"ref_5." not in calls[0]["body"]

        # Safety block still raises ImageModelSafetyRefusal on first attempt
        safety_calls = 0

        def safety_handler(req: httpx.Request) -> httpx.Response:
            nonlocal safety_calls
            safety_calls += 1
            return httpx.Response(
                502,
                json={"error": {"message": "upstream replied with text only: Blocked by the image tool's safety check."}},
            )

        await llm._http.aclose()
        llm._http = httpx.AsyncClient(transport=httpx.MockTransport(safety_handler))
        with pytest.raises(ImageModelSafetyRefusal):
            await llm.generate_image("blocked", ref_images=[(png_wide, "image/png")], model=MUSE_IMAGE_SPEC, edit_mode=True)
        assert safety_calls == 1
    finally:
        await llm._http.aclose()


@pytest.mark.asyncio
async def test_run_job_routes_qa_repair_to_muse_with_automatic_fallback(tmp_path: Path):
    draft_img = _png_bytes(384, 256, (40, 80, 120))  # exact 3:2, min_side>=256 for NOOP diff check
    repaired_muse = _png_bytes(384, 256, (170, 90, 60))
    repaired_gpt = _png_bytes(384, 256, (60, 170, 90))

    async def _run_case(mode: str, *, repair_setting: str = ""):
        db = Database(tmp_path / f"v370_{mode}.db")
        await db.connect()
        try:
            await db.upsert_chat(CID, f"MuseRepair_{mode}")
            await db.set_setting("visual_qa_enabled", "1")
            await db.set_setting("art_concepts_enabled", "0")
            await db.set_setting("image_model", "custom/gpt-image-2")
            if repair_setting:
                await db.set_setting("art_repair_model", repair_setting)
            gen_calls: list[dict] = []

            class _LLM:
                async def chat_complete(self, messages, **kw):
                    sk = str(kw.get("session_key") or "")
                    if sk == "prompt_master":
                        return {"content": json.dumps({"prompt": "Sunset rooftop cat scene", "checklist": ["4 paws"]})}
                    if sk.startswith("art_call_"):
                        return {"content": json.dumps({"do": "redo", "mode": "in_place", "fix": "[BR] cat has four paws"})}
                    raise AssertionError(f"Unexpected session_key: {sk}")

                async def generate_image(self, prompt, ref_images=None, model=None, edit_mode=False, aspect_ratio="", **kw):
                    gen_calls.append({
                        "model": model, "edit_mode": edit_mode, "aspect_ratio": aspect_ratio,
                        "refs": len(ref_images or []), "prompt": prompt,
                    })
                    if len(gen_calls) == 1:
                        return draft_img, "image/png"
                    if model == MUSE_IMAGE_SPEC:
                        if mode == "muse_ok":
                            return repaired_muse, "image/png"
                        if mode == "muse_qa2_fail":
                            return repaired_muse, "image/png"
                        if mode == "muse_err":
                            raise RuntimeError("Muse HTTP 502: text only")
                        if mode == "muse_noop":
                            return draft_img, "image/png"  # identical copy -> NOOP_EDIT fallback!
                    return repaired_gpt, "image/png"

            sender = SimpleNamespace(send_file_safe=AsyncMock(return_value=9701), send_burst=AsyncMock(return_value=[9702]))
            client = SimpleNamespace(get_me=AsyncMock(return_value=SimpleNamespace(id=999, username="slavik_bot")))
            st = Settings(db_path=tmp_path / f"v370_{mode}.db", muse_image_api_key="m2a-test")
            pipe = ArtPipeline(st, db, _LLM(), sender)
            pipe._get_chat_roster = AsyncMock(return_value=[])
            pipe._archive_generated_to_chat_gallery = AsyncMock()
            qa_seq = [
                (False, "[BR] у кота 3 лапы || FIX: [BR] cat has all four paws clearly visible"),
                (False, "[BR] у кота всё ещё 3 лапы") if mode == "muse_qa2_fail" else (True, ""),
            ]
            if mode == "muse_qa2_fail":
                qa_seq.append((True, ""))
            pipe.visual_qa_check = AsyncMock(side_effect=qa_seq)  # type: ignore[method-assign]

            job = pipe.spawn_background_art(
                client=client, chat={"chat_id": CID, "allow_nsfw": 0},
                chat_id=CID, reply_to_msg_id=50, user_id=1, user_name="Embro",
                raw_request="кот на крыше",
            )
            await asyncio.gather(*list(pipe._tasks))
            assert job.status == "done", job.error
            return job, gen_calls
        finally:
            await db.close()

    # 1) Happy path: explicit art_repair_model=muse/image handles in-place repair on inferred 3:2 AR
    job_ok, calls_ok = await _run_case("muse_ok", repair_setting=MUSE_IMAGE_SPEC)
    assert [c["model"] for c in calls_ok] == ["custom/gpt-image-2", MUSE_IMAGE_SPEC]
    assert calls_ok[1]["edit_mode"] is True and calls_ok[1]["aspect_ratio"] == "3:2"
    assert "[muse/image]" in job_ok.qa_verdict

    # 2) Muse error -> automatic fallback to custom/gpt-image-2
    job_err, calls_err = await _run_case("muse_err", repair_setting=MUSE_IMAGE_SPEC)
    assert [c["model"] for c in calls_err] == ["custom/gpt-image-2", MUSE_IMAGE_SPEC, "custom/gpt-image-2"]
    assert "[muse/image]" not in job_err.qa_verdict

    # 3) Muse NOOP_EDIT -> programmatic detector triggers automatic fallback to custom/gpt-image-2
    job_noop, calls_noop = await _run_case("muse_noop", repair_setting=MUSE_IMAGE_SPEC)
    assert [c["model"] for c in calls_noop] == ["custom/gpt-image-2", MUSE_IMAGE_SPEC, "custom/gpt-image-2"]
    assert "[muse/image]" not in job_noop.qa_verdict

    # 4) Muse edited image still fails QA #2 -> escalates once to custom/gpt-image-2 against clean original!
    job_esc, calls_esc = await _run_case("muse_qa2_fail", repair_setting=MUSE_IMAGE_SPEC)
    assert [c["model"] for c in calls_esc] == ["custom/gpt-image-2", MUSE_IMAGE_SPEC, "custom/gpt-image-2"]
    assert job_esc.qa_status == "passed"
    assert "[muse/image]" not in job_esc.qa_verdict

    # 5) Default (empty art_repair_model) and explicit "same" both use main image model (v37.18 art_1)
    _, calls_def = await _run_case("default_same", repair_setting="")
    assert [c["model"] for c in calls_def] == ["custom/gpt-image-2", "custom/gpt-image-2"]
    _, calls_same = await _run_case("same", repair_setting="same")
    assert [c["model"] for c in calls_same] == ["custom/gpt-image-2", "custom/gpt-image-2"]
