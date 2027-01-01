"""v36.5 Phase 2/2.5 regression tests for art direction, QA precision, sticker alpha, complexity parity, and chirality repair."""
from __future__ import annotations

import asyncio
import base64
import inspect
import io
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import numpy as np
import pytest
from PIL import Image, ImageDraw

from slavik_bot import art_evidence, art_review
from slavik_bot.art_pipeline import (
    _LIMB_REPOSE_FIX_RE,
    ArtPipeline,
    _build_qa_repair_prompt,
    _inspect_sticker_alpha_sync,
    _resolve_generation_complexity,
    _strip_conflicting_preserve_clauses,
    convert_image_to_sticker_webp,
    slice_sticker_sheet,
)
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.image_utils import (
    FALLBACK_REF_IMAGE_MODELS,
    FALLBACK_TEXT_IMAGE_MODELS,
    build_vision_fallback_chain,
)
from slavik_bot.llm import LLMClient
from slavik_bot.persona import SELF_LORE

CID = -100365
V3602_NEW_SCENE_CHARS = 9998


def _png_bytes(w: int = 128, h: int = 128, color=(80, 120, 180)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="PNG")
    return buf.getvalue()


@pytest.mark.asyncio
async def test_prompt_master_budget_pins_and_phase2_rules(tmp_path: Path):
    db = Database(tmp_path / "v365_pm.db")
    await db.connect()
    try:
        calls: list[dict] = []

        class _LLM:
            async def chat_complete(self, messages, **kw):
                calls.append({"messages": messages, **kw})
                return {"content": json.dumps({"prompt": "Scene, Medium & Mood: anime tavern"})}

        st = Settings(db_path=tmp_path / "v365_pm.db", cliproxy_api_key="k")
        pipe = ArtPipeline(settings=st, db=db, llm=_LLM(), sender=None, quotas=None)  # type: ignore[arg-type]

        pinned_new = (
            "3D-ориентацию ближней/дальней руки",
            "без наготы",
            "каноничный наряд",
            "не стерилизуй",
            "скрыты преградой/кадром",
            "НЕ вытаскивай скрытую ногу/руку с другой стороны чужого тела",
            "без прохода сквозь тела",
            "каждую конечность описывай 1 раз",
            "нескрещённые позы с разницей высоты/глубины",
            "в пределах реальной длины конечности",
            "без «резиновых» вытянутых ног/рук",
            "названных там существ/героев",
            "16:9|9:16|1:1|3:2|2:3",
            "КРОМЕ случая, когда заказ прямо просит превратить их в людей/аниме-героев",
            "впиши форму шара в IGNORE",
        )
        for allow_nsfw in (0, 1):
            calls.clear()
            await pipe.run_prompt_master("сцена", {"chat_id": CID, "allow_nsfw": allow_nsfw}, "Айзек", [])
            sys_txt = calls[0]["messages"][0]["content"]
            assert len(sys_txt) <= V3602_NEW_SCENE_CHARS, f"allow_nsfw={allow_nsfw}: {len(sys_txt)} > {V3602_NEW_SCENE_CHARS}"
            for phrase in pinned_new:
                if phrase in ("без наготы", "каноничный наряд", "не стерилизуй") and not allow_nsfw:
                    continue
                assert phrase in sys_txt, f"Missing pinned phrase {phrase!r} (allow_nsfw={allow_nsfw})"
            if allow_nsfw:
                assert "knees pressed snugly inward clamping the left and right sides of his helmet" in sys_txt
            else:
                assert "СТРОГО SFW" in sys_txt

        # Edit mode preserves required edit pins + natural resting hand rule (no forced "all 5 individual fingers") & small-panel eye color guidance
        calls.clear()
        await pipe.run_prompt_master("правка", {"chat_id": CID, "allow_nsfw": 0}, "Айзек", [], edit_mode=True)
        edit_sys = calls[0]["messages"][0]["content"]
        for ep in ("if present", "Change nothing else", "ПОЛНОСТЬЮ СТЕРЕТЬ", "Base Reference:", "Preserve:", "Preserve the original contact positions", "простейшую естественную позу", "crimson-red irises"):
            assert ep in edit_sys, f"Missing edit_mode pin {ep!r}"
        assert "НЕ вставляй `all 5 individual fingers`" in edit_sys

        skill_txt = (Path(__file__).resolve().parent.parent / "skills" / "art_and_references.md").read_text(encoding="utf-8")
        assert "простейшую естественную позу покоя" in skill_txt
        assert "не вставляй" in skill_txt and "all 5 individual fingers" in skill_txt

        # Advisors also preserve sphere-to-anime transformation exception
        assert "КРОМЕ случая, когда заказ прямо просит превратить их в людей/аниме-героев" in art_evidence.MUSE_ART_SYS_PROMPT
        assert "КРОМЕ случая, когда заказ прямо просит превратить их в людей/аниме-героев" in inspect.getsource(art_evidence.concepts)
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_art_director_context_broadened_alt_self_look(tmp_path: Path):
    """v37.28.1 (0% regex): requester `preferences.slavik_look` suppresses default anime-girl `self_look` cleanly,
    while default mode passes `self_look` explicitly marked as overridable by Prompt Master AI."""
    db = Database(tmp_path / "v365_look.db")
    await db.connect()
    try:
        for it in SELF_LORE:
            await db.upsert_lore(it["slug"], it["title"], it["aliases"], it["content"], "", "global")
        pipe = ArtPipeline(settings=Settings(db_path=tmp_path / "v365_look.db"), db=db, llm=SimpleNamespace(), sender=None, quotas=None)  # type: ignore[arg-type]

        canon_pref, _, _ = await pipe.art_director_context(
            CID,
            allow_nsfw=True,
            order_text="нарисуй себя с кофе",
            no_refs=False,
            requester_preferences={"slavik_look": "взрослый парень в обычной одежде"},
            requester_name="Шпион",
        )
        assert "Как он выглядит на картинках" not in canon_pref
        assert "взрослый парень в обычной одежде" in canon_pref

        canon_keep, _, _ = await pipe.art_director_context(
            CID, allow_nsfw=True, order_text="Славик в образе пирата", no_refs=False
        )
        assert "Как он выглядит на картинках" in canon_keep
        assert "ПО УМОЛЧАНИЮ" in canon_keep
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_visual_qa_sticker_alpha_foreshortened_hands_and_nsfw_repair_hint(tmp_path: Path):
    db = Database(tmp_path / "v365_qa.db")
    await db.connect()
    try:
        seen_tasks: list[str] = []

        class _LLM:
            async def chat_complete(self, messages, **kw):
                seen_tasks.append(messages[0]["content"][0]["text"])
                return {
                    "content": json.dumps({
                        "visible_text_count": 0,
                        "transcribed_text": [],
                        "neighbor_preserved": True,
                        "anatomy_observations": [],
                        "ok": True,
                        "severity": "none",
                        "problems": [],
                        "missing_people": [],
                        "unverified_resemblance": [],
                        "repair_hint": "",
                    })
                }

        pipe = ArtPipeline(settings=Settings(db_path=tmp_path / "v365_qa.db"), db=db, llm=_LLM(), sender=None, quotas=None)  # type: ignore[arg-type]

        # 1) Genuine transparent RGBA sticker -> injects programmatic alpha note & Gate-1 repair guidance when allow_nsfw=True
        im_tr = Image.new("RGBA", (128, 128), (0, 0, 0, 0))
        ImageDraw.Draw(im_tr).ellipse((24, 24, 104, 104), fill=(220, 60, 60, 255))
        buf_tr = io.BytesIO()
        im_tr.save(buf_tr, format="PNG")
        ok_tr, _ = await pipe.visual_qa_check(buf_tr.getvalue(), "image/png", "sticker", "gpt-6.1-terra", True, is_sticker=True)
        assert ok_tr is True
        t_tr = seen_tasks[-1]
        assert "ПРОГРАММНАЯ ПРОВЕРКА АЛЬФА-КАНАЛА: PNG уже имеет настоящий прозрачный фон" in t_tr
        assert "пост-обработка сама добавит 24px отступа" in t_tr
        assert t_tr.count("естественно расслабленные/покоящиеся кисти") == 1
        assert "недосчёт 2–4 пальцев" in t_tr
        assert "ракурсные 3/4 кисти в перспективе" in t_tr
        assert "stockinged knees/calves clamping both sides of his helmet" in t_tr

        # 2) Tightly-cropped transparent sticker (94% filled, trans_pct=6 < 8%, noisy hidden RGB under alpha=0) -> still has_alpha=True!
        im_tight = Image.new("RGBA", (100, 100), (120, 40, 190, 0))
        ImageDraw.Draw(im_tight).rectangle((0, 0, 30, 100), fill=(250, 10, 10, 0))
        ImageDraw.Draw(im_tight).rectangle((2, 2, 97, 97), fill=(40, 180, 220, 255))
        buf_tight = io.BytesIO()
        im_tight.save(buf_tight, format="PNG")
        ok_tight, _ = await pipe.visual_qa_check(buf_tight.getvalue(), "image/png", "sticker", "gpt-6.1-terra", False, is_sticker=True)
        assert ok_tight is True
        assert "ПРОГРАММНАЯ ПРОВЕРКА АЛЬФА-КАНАЛА: PNG уже имеет настоящий прозрачный фон" in seen_tasks[-1]

        # 3) Opaque non-uniform image with is_sticker=True -> forces ok=False even if VLM said ok=True
        im_op = Image.new("RGBA", (128, 128), (90, 140, 200, 255))
        ImageDraw.Draw(im_op).rectangle((0, 0, 64, 128), fill=(30, 190, 60, 255))
        ImageDraw.Draw(im_op).ellipse((40, 40, 88, 88), fill=(240, 50, 50, 255))
        buf_op = io.BytesIO()
        im_op.save(buf_op, format="PNG")
        ok_op, hint_op = await pipe.visual_qa_check(buf_op.getvalue(), "image/png", "sticker", "gpt-6.1-terra", False, is_sticker=True)
        assert ok_op is False and "прозрачный фон" in hint_op
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_run_job_skips_slavik_review_for_passing_sticker_and_routes_chirality_to_redraw(tmp_path: Path):
    db = Database(tmp_path / "v365_job.db")
    await db.connect()
    try:
        await db.upsert_chat(CID, "V365")
        await db.set_setting("visual_qa_enabled", "1")
        await db.set_setting("art_concepts_enabled", "0")
        png = _png_bytes(128, 128)
        gen_calls: list[dict] = []
        review_calls: list[dict] = []

        class _LLM:
            async def chat_complete(self, messages, **kw):
                sk = str(kw.get("session_key") or "")
                if sk == "prompt_master":
                    return {"content": json.dumps({"prompt": "Scene, Medium & Mood: sticker test", "checklist": ["ok"]})}
                if sk == "vision_art_qa":
                    if len(gen_calls) == 1:
                        return {"content": json.dumps({"ok": False, "severity": "critical", "transcribed_text": [], "visible_text_count": 0, "problems": ["mirrored hand chirality"], "repair_hint": "Fix mirrored hand"})}
                    return {"content": json.dumps({"ok": True, "severity": "none", "transcribed_text": [], "visible_text_count": 0, "problems": []})}
                if sk.startswith("art_call_"):
                    review_calls.append(dict(kw))
                    return {"content": json.dumps({"do": "redo", "mode": "in_place", "fix": "fix mirrored hand"})}
                raise AssertionError(f"Unexpected session_key: {sk}")

            async def generate_image(self, prompt, ref_images=None, model=None, edit_mode=False, **kw):
                gen_calls.append({"prompt": prompt, "edit_mode": edit_mode, "refs": len(ref_images or [])})
                return png, "image/png"

        sender = SimpleNamespace(send_file_safe=AsyncMock(return_value=9101), send_burst=AsyncMock(return_value=[9102]))
        client = SimpleNamespace(get_me=AsyncMock(return_value=SimpleNamespace(id=999, username="slavik_bot")))
        pipe = ArtPipeline(Settings(db_path=tmp_path / "v365_job.db"), db, _LLM(), sender)
        pipe._get_chat_roster = AsyncMock(return_value=[])
        pipe._archive_generated_to_chat_gallery = AsyncMock()

        # 1) Passing sticker (ok=True with minor margin note) MUST NOT call ask_slavik_about_art
        im_tr = Image.new("RGBA", (128, 128), (0, 0, 0, 0))
        ImageDraw.Draw(im_tr).ellipse((24, 24, 104, 104), fill=(220, 60, 60, 255))
        buf_tr = io.BytesIO()
        im_tr.save(buf_tr, format="PNG")
        pipe.visual_qa_check = AsyncMock(return_value=(True, "minor margin note"))
        pipe._llm_orig = None
        gen_calls.clear()
        review_calls.clear()

        async def _st_gen(prompt, ref_images=None, model=None, edit_mode=False, **kw):
            gen_calls.append({"prompt": prompt, "edit_mode": edit_mode})
            return buf_tr.getvalue(), "image/png"

        pipe.llm.generate_image = _st_gen  # type: ignore[assignment]
        job_st = pipe.spawn_background_art(
            client=client, chat={"chat_id": CID, "allow_nsfw": 0, "allow_stickers": 1},
            chat_id=CID, reply_to_msg_id=10, user_id=1, user_name="Embro",
            raw_request="кот стикер", as_sticker=True, no_refs=True,
        )
        await asyncio.gather(*list(pipe._tasks))
        assert job_st.status == "done"
        assert review_calls == [], "Passing sticker (ok=True) must skip ask_slavik_about_art"

        # 2) Fresh scene (edit_mode=False) with mirrored hand defect routes to redraw (not in_place!)
        pipe2 = ArtPipeline(Settings(db_path=tmp_path / "v365_job.db"), db, _LLM(), sender)
        pipe2._get_chat_roster = AsyncMock(return_value=[])
        pipe2._archive_generated_to_chat_gallery = AsyncMock()
        gen_calls.clear()
        review_calls.clear()
        job_ch = pipe2.spawn_background_art(
            client=client, chat={"chat_id": CID, "allow_nsfw": 0},
            chat_id=CID, reply_to_msg_id=11, user_id=1, user_name="Embro",
            raw_request="герой машет", as_sticker=False, no_refs=True,
        )
        await asyncio.gather(*list(pipe2._tasks))
        assert job_ch.status == "done"
        assert len(gen_calls) == 2
        assert gen_calls[1]["edit_mode"] is False, "Chirality trap on fresh scene must force redraw (edit_mode=False)"
    finally:
        await db.close()


def test_convert_sticker_strips_rgba_corner_dust_preserves_detached_opaque_heart_and_soft_outline_false():
    im = Image.new("RGBA", (256, 256), (0, 0, 0, 0))
    dr = ImageDraw.Draw(im)
    dr.ellipse((70, 70, 186, 186), fill=(40, 120, 220, 255))
    dr.ellipse((110, 110, 146, 146), fill=(255, 255, 255, 255))  # interior white preserved
    arr = np.asarray(im, dtype=np.uint8).copy()
    arr[3:8, 3:8] = (20, 20, 20, 50)  # corner semi-transparent dust
    arr[247:252, 247:252] = (20, 20, 20, 200)  # tiny 5x5=25px (<36px) detached speck -> stripped
    arr[12:30, 210:228] = (230, 50, 90, 255)  # 18x18=324px opaque (>=180) detached floating heart -> preserved!
    arr[64:70, 118:138] = (15, 15, 15, 90)  # low-alpha outer fringe
    buf = io.BytesIO()
    Image.fromarray(arr, mode="RGBA").save(buf, format="PNG")

    out_webp = convert_image_to_sticker_webp(buf.getvalue(), outline=True)
    with Image.open(io.BytesIO(out_webp)) as wim:
        assert wim.size == (512, 512) and wim.mode == "RGBA"
        wa = np.asarray(wim.getchannel("A"))
        rgb_arr = np.asarray(wim)[:, :, :3]
        assert wa[2, 2] == 0
        assert wa[256, 256] > 220
        # Interior white eye inside the blue circle is preserved (not chewed)
        assert ((rgb_arr[140:380, 140:380].min(axis=2) > 240) & (wa[140:380, 140:380] > 220)).any()
        # Verify sprite was NOT shrunk to bottom-right corner speck (247,247) and floating opaque heart at top-right WAS preserved
        nz_xs = np.where(wa > 128)[1]
        assert (nz_xs.max() - nz_xs.min()) > 400
        assert ((rgb_arr[:140, 340:, 0] > 180) & (wa[:140, 340:] > 128)).any()

    # outline=False preserves soft anti-aliased edge pixels (0 < alpha < 128)
    im_soft = Image.new("RGBA", (128, 128), (0, 0, 0, 0))
    ImageDraw.Draw(im_soft).ellipse((24, 24, 104, 104), fill=(50, 120, 220, 255))
    b_soft = io.BytesIO()
    im_soft.save(b_soft, format="PNG")
    out_soft = convert_image_to_sticker_webp(b_soft.getvalue(), outline=False)
    with Image.open(io.BytesIO(out_soft)) as sim:
        sa = np.asarray(sim.getchannel("A"))
        assert ((sa > 0) & (sa < 128)).any(), "outline=False should preserve soft anti-aliasing"


@pytest.mark.asyncio
async def test_complexity_and_generate_sync_parity(tmp_path: Path):
    assert _resolve_generation_complexity(edit_mode=True, as_sticker=False, ref_images=[], raw_request="fix", prompt="Base Reference:") == "medium"
    assert _resolve_generation_complexity(edit_mode=False, as_sticker=False, ref_images=[(_png_bytes(), "image/png")] * 2, raw_request="комикс", prompt="Panel 1:") == ""

    db = Database(tmp_path / "v365_sync.db")
    await db.connect()
    try:
        await db.upsert_chat(CID, "Sync")
        await db.set_setting("visual_qa_enabled", "0")
        seen_gen: list[dict] = []
        seen_pm: list[str] = []

        class _LLM:
            async def chat_complete(self, messages, **kw):
                u = messages[1]["content"]
                seen_pm.append("\n".join(p.get("text", "") for p in u if p.get("type") == "text") if isinstance(u, list) else str(u))
                return {"content": json.dumps({
                    "prompt": "Scene, Medium & Mood: hero",
                    "crops": [{"slot": 2, "operation": "isolate_subject", "reason": "multiple characters", "box": [100, 100, 900, 900]}],
                })}

            async def generate_image(self, prompt, **kw):
                seen_gen.append({"prompt": prompt, **kw})
                return _png_bytes(), "image/png"

        pipe = ArtPipeline(Settings(db_path=tmp_path / "v365_sync.db"), db, _LLM(), None)  # type: ignore[arg-type]
        pipe._download_safe_ref_url = AsyncMock(side_effect=[None, (_png_bytes(), "image/png")])  # type: ignore[method-assign]
        long_notes = ("детальное указание " * 65) + "TAIL_MARKER_1400"
        assert 900 < len(long_notes) < 1400

        await pipe.generate_sync(
            client=None, chat={"chat_id": CID, "allow_nsfw": 0}, user_id=1, user_name="Embro",
            raw_request="герой", ref_urls=["https://ex.org/1.png", "https://ex.org/2.png"],
            ref_notes=long_notes, edit_mode=False,
        )
        assert "TAIL_MARKER_1400" in seen_pm[0]
        assert "Image #1 (requested slot #2)" in seen_gen[0]["prompt"]
        assert "re-indexed sequentially Image #1..1 above" in seen_gen[0]["prompt"]
        assert "Image(s) #1 were isolated cleanly" in seen_gen[0]["prompt"]
        assert seen_gen[0].get("complexity", "") == ""
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_repair_prompt_strips_conflicting_preserve_and_art_review_blocks_nsfw_slang(tmp_path: Path):
    # Wave 3 constitutional contract: explicit model `repose_targets` strips conflicting Preserve pose clauses (zero regex guessing on `fix`).
    rep = _build_qa_repair_prompt(
        "Base Reference: Image 1\nChange: Move hand\nPreserve: Faces, outfit, Preserve the original contact positions of hands, lighting, and tavern background.\n\nConstraints: no text.",
        "chirality || FIX: Move left hand behind her back",
        edit_mode=True, in_place=False,
        repose_targets=["left hand"],
    )
    assert "Preserve the original contact positions" not in rep
    assert "Faces, outfit" in rep and "lighting, and tavern background." in rep
    assert "\n\nConstraints: no text." in rep

    # Multi-sentence Preserve block keeps background while stripping pose across sentences when repose_targets is explicit
    rep_multi = _build_qa_repair_prompt(
        "Base Reference: Image 1\nChange: Move hand\nPreserve: Faces. Also keep the character's pose and background.\n\nConstraints: none",
        "FIX: Move arm",
        edit_mode=True, in_place=False,
        repose_targets=["right arm"],
    )
    assert "character's pose" not in rep_multi and "background" in rep_multi and "\n\nConstraints: none" in rep_multi

    db = Database(tmp_path / "v365_rev.db")
    await db.connect()
    try:
        # 1) Wave 3 constitutional contract: zero Python keyword censorship of Slavik's fix —
        # both QA fix_hint and Slavik's direction are preserved cleanly (provider's own filter handles safety).
        mock_llm = SimpleNamespace(chat_complete=AsyncMock(return_value={
            "content": json.dumps({
                "do": "redo", "mode": "redraw",
                "fix": "keep comedic front 3/4 framing cleanly",
                "repose_targets": ["left hand"],
            })
        }))
        call = await art_review.ask_slavik_about_art(
            db=db, llm=mock_llm, settings=Settings(), chat={"chat_id": CID, "allow_nsfw": 1},
            author="Embro", order="душит ляжками",
            remark="плохая поза || FIX: Front 3/4 two-shot with stockinged knees clamping both sides of his helmet",
            image_part=None, can_redo=True,
        )
        assert call.redo is True
        assert call.repose_targets == ("left hand",)
        assert "keep comedic front 3/4 framing cleanly" in call.fix
        assert "stockinged knees clamping both sides of his helmet" in call.fix

        # 2) allow_nsfw=1 + clean English slavik_fix -> PRESERVED even when order contains 18+ Russian words!
        mock_llm_en = SimpleNamespace(chat_complete=AsyncMock(return_value={
            "content": json.dumps({"do": "redo", "mode": "redraw", "fix": "Fix her left hand holding the mug cleanly"})
        }))
        call_en = await art_review.ask_slavik_about_art(
            db=db, llm=mock_llm_en, settings=Settings(), chat={"chat_id": CID, "allow_nsfw": 1},
            author="Embro", order="душит ляжками и заставляет бухать",
            remark="плохая кисть || FIX: Keep front 3/4 two-shot",
            image_part=None, can_redo=True,
        )
        assert call_en.redo is True
        assert "Fix her left hand holding the mug cleanly" in call_en.fix
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_sticker_sheet_job_uses_orig_cache_enclosed_pocket_rule_and_second_qa(tmp_path: Path):
    db = Database(tmp_path / "v365_sheet.db")
    await db.connect()
    try:
        await db.upsert_chat(CID, "Sheet")
        await db.set_setting("visual_qa_enabled", "1")
        white_sheet = Image.new("RGB", (400, 400), (255, 255, 255))
        sdr = ImageDraw.Draw(white_sheet)
        for cx, cy in ((100, 100), (300, 100), (100, 300), (300, 300)):
            sdr.ellipse((cx - 45, cy - 45, cx + 45, cy + 45), fill=(60, 140, 220))
        sbuf = io.BytesIO()
        white_sheet.save(sbuf, format="PNG")
        sheet_png = sbuf.getvalue()

        pipe = ArtPipeline(Settings(db_path=tmp_path / "v365_sheet.db"), db, SimpleNamespace(), None)  # type: ignore[arg-type]
        pipe._save_art_original_sync(CID, 777, _png_bytes(64, 64), "image/png")

        gen_prompts: list[str] = []
        async def _gen(prompt, **kw):
            gen_prompts.append(prompt)
            return sheet_png, "image/png"

        pipe.llm = SimpleNamespace(generate_image=_gen)
        pipe.visual_qa_check = AsyncMock(side_effect=[(False, "gray background"), (True, ""), (True, "")])
        pipe.sender = SimpleNamespace(send_file_safe=AsyncMock(side_effect=[801, 802, 803]), send_burst=AsyncMock(return_value=[804]))
        client = SimpleNamespace(get_me=AsyncMock(return_value=SimpleNamespace(id=999, username="slavik_bot")), get_messages=AsyncMock(side_effect=AssertionError("should use cached original first")))

        job = pipe.spawn_sticker_pack_sheet(
            client=client, chat={"chat_id": CID, "allow_nsfw": 0, "allow_stickers": 1},
            chat_id=CID, reply_to_msg_id=12, user_id=1, user_name="Embro",
            raw_request="кот", count=4, ref_msg_ids=[777],
        )
        await asyncio.gather(*list(pipe._tasks))
        assert job.status == "done", job.error
        assert len(gen_prompts) == 2
        assert "Solid filled shapes only; avoid hollow enclosed background outlines" in gen_prompts[0]
        assert "NEVER gray backdrop" in gen_prompts[1]
        assert pipe.visual_qa_check.await_count == 3  # sheet QA #1 + repair QA #2 + post-slice WebP contact-sheet QA #3
        saved = await db.get_art_generation(CID, 801)
        assert saved is not None and saved["qa_verdict"].startswith("ПЕРЕДЕЛАНО, теперь OK")

        # Failed repair regeneration records honest НАЙДЕНО verdict instead of "пропущена"
        pipe_fail = ArtPipeline(Settings(db_path=tmp_path / "v365_sheet.db"), db, SimpleNamespace(), None)  # type: ignore[arg-type]
        gen_n = {"n": 0}

        async def _gen_fail(prompt, **kw):
            gen_n["n"] += 1
            if gen_n["n"] == 2:
                raise RuntimeError("repair timeout")
            return sheet_png, "image/png"

        pipe_fail.llm = SimpleNamespace(generate_image=_gen_fail)
        pipe_fail.visual_qa_check = AsyncMock(return_value=(False, "gray backdrop"))
        pipe_fail.sender = SimpleNamespace(send_file_safe=AsyncMock(side_effect=[811, 812, 813]), send_burst=AsyncMock(return_value=[814]))
        job_fail = pipe_fail.spawn_sticker_pack_sheet(
            client=client, chat={"chat_id": CID, "allow_nsfw": 0, "allow_stickers": 1},
            chat_id=CID, reply_to_msg_id=13, user_id=1, user_name="Embro",
            raw_request="кот", count=4,
        )
        await asyncio.gather(*list(pipe_fail._tasks))
        assert job_fail.status == "done" and job_fail.qa_verdict.startswith("НАЙДЕНО, переделать не получилось:")
    finally:
        await db.close()


def test_in_place_repair_remaps_refs_and_truncates_cleanly_without_stripping_non_preserve():
    long_tail = " ".join(["vivid lighting and detailed cloak"] * 60) + " FINAL_TAIL_WORD"
    raw_prompt = (
        "Scene, Medium & Mood: Hero from Image 1 stands by Image #5 tavern; cameo from Image #6 is behind. "
        + long_tail
    )
    rep = _build_qa_repair_prompt(
        raw_prompt,
        "Fix shading on cloak",
        edit_mode=False,
        in_place=True,
        ref_labels=["Reference image #5 (ref 5)"],
    )
    # #840198: one wrong letter, and the repair carried the whole order again, so the painter redrew 89% of a good picture.
    # A local repair now holds the fix and what to preserve, nothing of the scene that could be executed twice.
    assert "Change only this: Fix shading on cloak" in rep
    assert not any(word in rep for word in ("tavern", "Scene, Medium", "vivid lighting", "FINAL_TAIL_WORD"))
    assert "Image #1: the picture to repair" in rep and "Image #2: original reference" in rep and "ref 5" in rep

    # _strip_conflicting_preserve_clauses NEVER strips pose words when Preserve:/Keep: is absent
    no_preserve = "Scene & Acting: Knight holds a dynamic pose with hand positions ready and contact positions braced."
    assert _strip_conflicting_preserve_clauses(no_preserve) == no_preserve

    # Explicit Keep: block IS cleaned while keeping surrounding sections intact
    with_keep = "Change: Repose arm\nKeep: Faces, the character's pose, and tavern background.\n\nConstraints: none"
    cleaned_keep = _strip_conflicting_preserve_clauses(with_keep)
    assert "character's pose" not in cleaned_keep and "tavern background" in cleaned_keep

    # _LIMB_REPOSE_FIX_RE ignores bare "hand"/"finger" but matches genuine repose/chirality terms
    assert not _LIMB_REPOSE_FIX_RE.search("Fix the 6th finger on her left hand shading")
    assert _LIMB_REPOSE_FIX_RE.search("Move left hand behind her back")
    assert _LIMB_REPOSE_FIX_RE.search("two right hands")
    assert _LIMB_REPOSE_FIX_RE.search("убери лишнюю руку")


@pytest.mark.asyncio
async def test_visual_qa_ignores_spurious_unverified_and_handles_incomplete_sticker_alpha(tmp_path: Path):
    db = Database(tmp_path / "v365_qa_edge.db")
    await db.connect()
    try:
        # 1) no_refs=True (no exp_p, no refs, no unv_p) -> ignores spurious VLM unverified_resemblance
        class _LLM_Spurious:
            async def chat_complete(self, messages, **kw):
                return {
                    "content": json.dumps({
                        "visible_text_count": 0,
                        "transcribed_text": [],
                        "ok": True,
                        "severity": "none",
                        "problems": [],
                        "missing_people": [],
                        "unverified_resemblance": ["Неизвестный герой"],
                        "repair_hint": "",
                    })
                }

        pipe = ArtPipeline(Settings(db_path=tmp_path / "v365_qa_edge.db"), db, _LLM_Spurious(), None)  # type: ignore[arg-type]
        ok_sp, hint_sp = await pipe.visual_qa_check(_png_bytes(128, 128), "image/png", "scene", "gpt-6.1-terra", False)
        assert ok_sp is True and hint_sp == ""

        # 2) ok=True + not complete + empty problems + unv_note -> returns qa_skipped (NOT False!)
        class _LLM_Partial:
            async def chat_complete(self, messages, **kw):
                return {
                    "content": json.dumps({
                        "ok": True,
                        "problems": [],
                        "unverified_resemblance": ["Embro"],
                    })
                }

        pipe_p = ArtPipeline(Settings(db_path=tmp_path / "v365_qa_edge.db"), db, _LLM_Partial(), None)  # type: ignore[arg-type]
        ok_pt, hint_pt = await pipe_p.visual_qa_check(
            _png_bytes(128, 128), "image/png", "scene", "gpt-6.1-terra", False,
            expected_people=["Embro"],
        )
        assert ok_pt is True and hint_pt == "qa_skipped"

        # 3) sticker_missing_alpha=True + QA transport failure (res is None) or incomplete JSON -> MUST return False!
        im_op = Image.new("RGBA", (128, 128), (90, 140, 200, 255))
        ImageDraw.Draw(im_op).rectangle((0, 0, 64, 128), fill=(30, 190, 60, 255))
        ImageDraw.Draw(im_op).ellipse((40, 40, 88, 88), fill=(240, 50, 50, 255))
        buf_op = io.BytesIO()
        im_op.save(buf_op, format="PNG")
        op_bytes = buf_op.getvalue()

        class _LLM_Fail:
            async def chat_complete(self, messages, **kw):
                raise RuntimeError("vision gateway down")

        pipe_f = ArtPipeline(Settings(db_path=tmp_path / "v365_qa_edge.db"), db, _LLM_Fail(), None)  # type: ignore[arg-type]
        ok_sf, hint_sf = await pipe_f.visual_qa_check(op_bytes, "image/png", "sticker", "gpt-6.1-terra", False, is_sticker=True)
        assert ok_sf is False and "отсутствует прозрачный фон" in hint_sf and "|| FIX:" in hint_sf

        class _LLM_BadJSON:
            async def chat_complete(self, messages, **kw):
                return {"content": '{"incomplete": true}'}

        pipe_b = ArtPipeline(Settings(db_path=tmp_path / "v365_qa_edge.db"), db, _LLM_BadJSON(), None)  # type: ignore[arg-type]
        ok_sb, hint_sb = await pipe_b.visual_qa_check(op_bytes, "image/png", "sticker", "gpt-6.1-terra", False, is_sticker=True)
        assert ok_sb is False and "отсутствует прозрачный фон" in hint_sb and "|| FIX:" in hint_sb
    finally:
        await db.close()


def test_sticker_alpha_edge_cases_3_corners_and_stray_pixel():
    # 3 transparent corners + 1 corner touched by tail -> has_alpha=True
    im_3c = Image.new("RGBA", (100, 100), (0, 0, 0, 0))
    ImageDraw.Draw(im_3c).rectangle((20, 20, 99, 99), fill=(200, 80, 60, 255))
    b3 = io.BytesIO()
    im_3c.save(b3, format="PNG")
    info = _inspect_sticker_alpha_sync(b3.getvalue())
    assert info["checked"] is True and info["has_alpha"] is True

    # White studio background with 1 stray semi-transparent pixel -> still floodfilled to transparent WebP!
    im_stray = Image.new("RGBA", (160, 160), (255, 255, 255, 255))
    ImageDraw.Draw(im_stray).ellipse((45, 45, 115, 115), fill=(40, 120, 220, 255))
    im_stray.putpixel((80, 80), (40, 120, 220, 150))  # single stray pixel < 200
    bs = io.BytesIO()
    im_stray.save(bs, format="PNG")
    webp_out = convert_image_to_sticker_webp(bs.getvalue(), outline=True)
    with Image.open(io.BytesIO(webp_out)) as wim:
        wa = np.asarray(wim.getchannel("A"))
        assert wa[2, 2] == 0, "Single stray pixel must not disable studio floodfill"
        assert wa[256, 256] > 200


@pytest.mark.asyncio
async def test_in_place_second_qa_uses_fresh_copy_and_ok_with_notes_skips_slavik_review(tmp_path: Path):
    db = Database(tmp_path / "v365_qa2.db")
    await db.connect()
    try:
        await db.upsert_chat(CID, "QA2")
        await db.set_setting("visual_qa_enabled", "1")
        await db.set_setting("art_concepts_enabled", "0")
        png1 = _png_bytes(160, 160, (40, 80, 120))
        png2 = _png_bytes(160, 160, (120, 160, 40))

        qa_seen: list[dict] = []
        review_calls: list[dict] = []
        gen_n = {"n": 0}

        class _LLM:
            async def chat_complete(self, messages, **kw):
                sk = str(kw.get("session_key") or "")
                if sk == "prompt_master":
                    return {"content": json.dumps({"prompt": "Scene, Medium & Mood: hero from Image #1", "checklist": ["ok"]})}
                if sk.startswith("art_call_"):
                    review_calls.append(dict(kw))
                    return {"content": json.dumps({"do": "redo", "mode": "in_place", "fix": "brighten eyes"})}
                raise AssertionError(f"Unexpected session_key: {sk}")

            async def generate_image(self, prompt, ref_images=None, model=None, edit_mode=False, **kw):
                gen_n["n"] += 1
                return (png1 if gen_n["n"] == 1 else png2), "image/png"

        sender = SimpleNamespace(send_file_safe=AsyncMock(return_value=9201), send_burst=AsyncMock(return_value=[9202]))
        client = SimpleNamespace(get_me=AsyncMock(return_value=SimpleNamespace(id=999, username="slavik_bot")))
        pipe = ArtPipeline(Settings(db_path=tmp_path / "v365_qa2.db"), db, _LLM(), sender)
        pipe._get_chat_roster = AsyncMock(return_value=[])
        pipe._archive_generated_to_chat_gallery = AsyncMock()
        pipe._download_safe_ref_url = AsyncMock(return_value=(_png_bytes(128, 128, (200, 50, 50)), "image/png"))

        async def _fake_qa(img_bytes, mime, prompt, vis_model, allow_nsfw, **kw):
            qa_seen.append({
                "prompt": prompt,
                "edit_mode": kw.get("edit_mode"),
                "ref_count": len(kw.get("ref_images") or []),
                "ref_labels": list(kw.get("ref_labels") or []),
                "ref_slots": list(kw.get("ref_slots") or []),
            })
            if len(qa_seen) == 1:
                return False, "dim eyes || FIX: brighten eyes"
            return True, "minor background nitpick"

        pipe.visual_qa_check = _fake_qa  # type: ignore[method-assign]

        job = pipe.spawn_background_art(
            client=client, chat={"chat_id": CID, "allow_nsfw": 0},
            chat_id=CID, reply_to_msg_id=20, user_id=1, user_name="Embro",
            raw_request="герой", ref_urls=["https://ex.org/a.png"],
        )
        await asyncio.gather(*list(pipe._tasks))
        assert job.status == "done"
        assert len(qa_seen) == 2
        assert qa_seen[0]["edit_mode"] is False and qa_seen[0]["ref_count"] == 1
        assert qa_seen[1]["edit_mode"] is True and qa_seen[1]["ref_count"] == 2
        assert qa_seen[1]["ref_slots"] == [1, 2]
        assert "current draft render to repair in-place" in qa_seen[1]["ref_labels"][0]
        assert qa_seen[1]["ref_labels"][1].startswith("Reference image #2")

        # Non-sticker art with ok=True and non-empty minor notes MUST NOT call ask_slavik_about_art
        qa_seen.clear()
        review_calls.clear()
        gen_n["n"] = 0

        async def _ok_with_notes_qa(img_bytes, mime, prompt, vis_model, allow_nsfw, **kw):
            return True, "minor note about sleeve"

        pipe.visual_qa_check = _ok_with_notes_qa  # type: ignore[method-assign]
        job_ok = pipe.spawn_background_art(
            client=client, chat={"chat_id": CID, "allow_nsfw": 0},
            chat_id=CID, reply_to_msg_id=21, user_id=1, user_name="Embro",
            raw_request="герой", no_refs=True,
        )
        await asyncio.gather(*list(pipe._tasks))
        assert job_ok.status == "done"
        assert job_ok.qa_status == "passed_with_notes"
        assert job_ok.qa_verdict.startswith("OK (замечания:")
        assert review_calls == [], "Passing non-sticker art (ok=True) must skip ask_slavik_about_art"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_skipped_ref_slot_remaps_prompt_body_and_nsfw_sheet_message(tmp_path: Path):
    db = Database(tmp_path / "v365_remap.db")
    await db.connect()
    try:
        await db.upsert_chat(CID, "Remap")
        await db.set_setting("visual_qa_enabled", "0")
        await db.set_setting("art_concepts_enabled", "0")
        seen_gen: list[str] = []

        class _LLM:
            async def chat_complete(self, messages, **kw):
                return {"content": json.dumps({
                    "prompt": "Scene, Medium & Mood: Hero from Image #2 enters tavern from Image 1.",
                })}

            async def generate_image(self, prompt, **kw):
                seen_gen.append(prompt)
                return _png_bytes(128, 128), "image/png"

        sender = SimpleNamespace(send_file_safe=AsyncMock(return_value=9301), send_burst=AsyncMock(return_value=[9302]))
        client = SimpleNamespace(get_me=AsyncMock(return_value=SimpleNamespace(id=999, username="slavik_bot")))
        pipe = ArtPipeline(Settings(db_path=tmp_path / "v365_remap.db"), db, _LLM(), sender)
        pipe._get_chat_roster = AsyncMock(return_value=[])
        pipe._archive_generated_to_chat_gallery = AsyncMock()
        pipe._download_safe_ref_url = AsyncMock(side_effect=[None, (_png_bytes(), "image/png")])  # type: ignore[method-assign]

        # 1) generate_sync remaps prompt body
        await pipe.generate_sync(
            client=client, chat={"chat_id": CID, "allow_nsfw": 0}, user_id=1, user_name="Embro",
            raw_request="герой", ref_urls=["https://ex.org/1.png", "https://ex.org/2.png"],
        )
        assert "Hero from Image #1 enters tavern from unavailable reference (requested slot #1)." in seen_gen[-1]

        # 2) _run_job remaps prompt body
        pipe._download_safe_ref_url = AsyncMock(side_effect=[None, (_png_bytes(), "image/png")])  # type: ignore[method-assign]
        job = pipe.spawn_background_art(
            client=client, chat={"chat_id": CID, "allow_nsfw": 0},
            chat_id=CID, reply_to_msg_id=30, user_id=1, user_name="Embro",
            raw_request="герой", ref_urls=["https://ex.org/1.png", "https://ex.org/2.png"],
        )
        await asyncio.gather(*list(pipe._tasks))
        assert job.status == "done"
        assert "Hero from Image #1 enters tavern from unavailable reference (requested slot #1)." in seen_gen[-1]

        # 3) _run_sticker_sheet_job in allow_nsfw=1 chat shows honest non-pack message
        white_sheet = Image.new("RGB", (400, 400), (255, 255, 255))
        sdr = ImageDraw.Draw(white_sheet)
        for cx, cy in ((100, 100), (300, 100), (100, 300), (300, 300)):
            sdr.ellipse((cx - 45, cy - 45, cx + 45, cy + 45), fill=(60, 140, 220))
        sbuf = io.BytesIO()
        white_sheet.save(sbuf, format="PNG")
        sheet_png = sbuf.getvalue()

        async def _gen_sheet(prompt, **kw):
            return sheet_png, "image/png"

        pipe.llm = SimpleNamespace(generate_image=_gen_sheet)
        burst_texts: list[str] = []

        async def _cap_burst(client, chat_id, text, **kw):
            burst_texts.append(text)
            return [9401]

        pipe.sender = SimpleNamespace(send_file_safe=AsyncMock(side_effect=[9411, 9412, 9413]), send_burst=_cap_burst)
        job_nsfw = pipe.spawn_sticker_pack_sheet(
            client=client, chat={"chat_id": CID, "allow_nsfw": 1, "allow_stickers": 1},
            chat_id=CID, reply_to_msg_id=31, user_id=1, user_name="Embro",
            raw_request="кот", count=4,
        )
        await asyncio.gather(*list(pipe._tasks))
        assert job_nsfw.status == "done"
        assert burst_texts and "в общий публичный пак из 18+ чата не заливаю" in burst_texts[-1]
        assert "не вышло" not in burst_texts[-1]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_concepts_shared_22s_deadline_reserves_glm_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db = Database(tmp_path / "v365_deadline.db")
    await db.connect()
    try:
        await db.set_setting("art_concepts_enabled", "1")
        await db.set_setting("style_coach_model", "custom/glm-5.3-flash")

        # Fake monotonic clock so we test exact timeout arithmetic with zero real wall-clock delay
        now_t = {"t": 100.0}
        monkeypatch.setattr("time.monotonic", lambda: now_t["t"])

        seen_timeouts: list[tuple[str, float]] = []

        class _DeadlineLLM:
            settings = SimpleNamespace(muse_image_api_key="local-key")
            custom_base_url = "https://ikhdev.local"
            custom_api_key = "paid-key"
            custom_models = ("gemini-4-helium", "glm-5.3-flash")

            async def muse_idea(self, brief: str, *, timeout: float = 16.0, system_prompt: str = "") -> str:
                seen_timeouts.append(("muse-chat", float(timeout)))
                now_t["t"] += 12.0  # Muse uses full 12s -> 10s remains of 22s stage deadline
                return ""

            async def chat_complete(self, messages, **kw):
                mdl = str(kw.get("model") or "")
                to = float(kw.get("timeout") or 0.0)
                seen_timeouts.append((mdl, to))
                if "gemini" in mdl:
                    now_t["t"] += to
                    raise TimeoutError("helium slow")
                return {"content": "1. Идея от GLM.", "model": mdl}

        out = await art_evidence.concepts(db, _DeadlineLLM(), {"chat_id": -100365}, "таверна")
        assert out == "1. Идея от GLM."
        assert seen_timeouts[0] == ("muse-chat", 12.0)
        assert seen_timeouts[1][0] == "custom/gemini-4-helium"
        assert seen_timeouts[1][1] == pytest.approx(6.0, abs=0.05)  # 10s remaining - 4s reserved = 6s
        assert seen_timeouts[2][0] == "custom/glm-5.3-flash"
        assert seen_timeouts[2][1] >= 4.0
    finally:
        await db.close()


def test_vision_fallback_chain_and_image_pools_include_custom_without_gemini():
    for pool in (FALLBACK_REF_IMAGE_MODELS, FALLBACK_TEXT_IMAGE_MODELS):
        assert "custom/gpt-image-2.5-sunburst" in pool
        assert "custom/gpt-image-2" in pool
        assert not any("gemini" in m.lower() for m in pool)
        assert pool.index("custom/gpt-image-2.5-sunburst") > pool.index("gpt-image-2.5")
        assert pool.index("custom/gpt-image-2") > pool.index("custom/gpt-image-2.5-sunburst")

    st_no_custom = Settings(cliproxy_api_key="cp-key", openrouter_api_key="or-key")
    chain_no_custom = build_vision_fallback_chain(
        "opencode-go/muse-ember-1.1",
        aux_model="opencode-go/deepseek-v4.1-flash",
        settings=st_no_custom,
    )
    assert "custom/gpt-6.1-terra" not in chain_no_custom
    assert "custom/muse-ember-1.1" not in chain_no_custom

    st_custom = Settings(
        cliproxy_api_key="cp-key",
        openrouter_api_key="or-key",
        custom_llm_base_url="https://custom.example/v1",
        custom_llm_api_key="custom-key",
    )
    chain_custom = build_vision_fallback_chain(
        "opencode-go/muse-ember-1.1",
        aux_model="opencode-go/deepseek-v4.1-flash",
        settings=st_custom,
    )
    assert chain_custom.index("gpt-6.1-terra") < chain_custom.index("openrouter/meta/muse-ember-1.1")
    assert chain_custom.index("openrouter/meta/muse-ember-1.1") < chain_custom.index("custom/gpt-6.1-terra")
    assert chain_custom.index("custom/gpt-6.1-terra") < chain_custom.index("custom/muse-ember-1.1")
    assert chain_custom.index("custom/muse-ember-1.1") < chain_custom.index("opencode-go/deepseek-v4.1-flash")
    assert not any("gemini" in m.lower() for m in chain_custom)

    # Also detects custom provider via llm.custom_base_url + llm.custom_api_key
    fake_llm = SimpleNamespace(custom_base_url="https://custom.example/v1", custom_api_key="custom-key")
    chain_via_llm = build_vision_fallback_chain("gpt-6.1-terra", settings=st_no_custom, llm=fake_llm)
    assert "custom/gpt-6.1-terra" in chain_via_llm and "custom/muse-ember-1.1" in chain_via_llm


@pytest.mark.asyncio
async def test_generate_image_falls_back_to_custom_sunburst_on_503_and_skips_when_unset():
    png = _png_bytes(128, 128)
    b64 = base64.b64encode(png).decode("ascii")

    class _Resp:
        def __init__(self, code: int, payload: dict):
            self.status_code = code
            self.is_success = 200 <= code < 300
            self._payload = payload
            self.text = json.dumps(payload)

        def json(self):
            return self._payload

    # 1) custom_* configured: 503 on CLIProxyAPI -> falls back to custom/gpt-image-2.5-sunburst (both edit and text modes)
    st_custom = Settings(
        cliproxy_base_url="https://cliproxy.example/v1",
        cliproxy_api_key="cp-key",
        custom_llm_base_url="https://custom.example/v1",
        custom_llm_api_key="custom-key",
        default_image_model="gpt-image-2.6",
    )
    llm_custom = LLMClient(st_custom)
    try:
        calls: list[tuple[str, str, dict]] = []

        async def _post_503_then_custom(url: str, **kw):
            data = dict(kw.get("data") or kw.get("json") or {})
            calls.append((url, str(data.get("model") or ""), data))
            if url.startswith("https://cliproxy.example/"):
                return _Resp(503, {"error": {"message": "credential_quota"}})
            assert url.startswith("https://custom.example/v1/")
            assert (kw.get("headers") or {}).get("Authorization") == "Bearer custom-key"
            return _Resp(200, {"data": [{"b64_json": b64}]})

        llm_custom._http.post = _post_503_then_custom  # type: ignore[method-assign]
        meta_ref: dict = {}
        out_b, out_m = await llm_custom.generate_image(
            "edit hero",
            ref_images=[(png, "image/png")],
            model="gpt-image-2.6",
            edit_mode=True,
            meta_out=meta_ref,
        )
        assert out_b == png and out_m == "image/png"
        assert meta_ref["actual_model"] == "custom/gpt-image-2.5-sunburst"
        assert meta_ref["used_refs"] is True
        custom_edit_call = [c for c in calls if c[0].startswith("https://custom.example/")][-1]
        assert custom_edit_call[0].endswith("/images/edits")
        assert custom_edit_call[1] == "gpt-image-2.5-sunburst"
        assert "input_fidelity" not in custom_edit_call[2]

        # Fresh text-to-image call after CLIProxy models cooled -> also lands on custom/gpt-image-2.5-sunburst
        calls.clear()
        meta_txt: dict = {}
        out_b2, _ = await llm_custom.generate_image("draw castle", model="gpt-image-2.6", meta_out=meta_txt)
        assert out_b2 == png and meta_txt["actual_model"] == "custom/gpt-image-2.5-sunburst"
        assert calls[-1][0].endswith("/images/generations") and calls[-1][1] == "gpt-image-2.5-sunburst"
    finally:
        await llm_custom.close()

    # 2) custom_* unset: custom/* candidates MUST be skipped cleanly
    llm_no_custom = LLMClient(Settings(
        cliproxy_base_url="https://cliproxy.example/v1",
        cliproxy_api_key="cp-key",
        default_image_model="gpt-image-2.6",
    ))
    try:
        seen_urls_and_models: list[tuple[str, str]] = []

        async def _post_all_503(url: str, **kw):
            data = dict(kw.get("data") or kw.get("json") or {})
            seen_urls_and_models.append((url, str(data.get("model") or "")))
            return _Resp(503, {"error": {"message": "credential_quota"}})

        llm_no_custom._http.post = _post_all_503  # type: ignore[method-assign]
        with pytest.raises(RuntimeError, match="Не удалось"):
            await llm_no_custom.generate_image("draw castle", ref_images=[(png, "image/png")], edit_mode=True)
        assert seen_urls_and_models
        assert all("gpt-image-2.5-sunburst" not in m for _, m in seen_urls_and_models)
        assert all(u.startswith("https://cliproxy.example/") for u, _ in seen_urls_and_models)
    finally:
        await llm_no_custom.close()


@pytest.mark.asyncio
async def test_ask_slavik_about_art_falls_back_across_review_chain_on_503(tmp_path: Path):
    db = Database(tmp_path / "v365_art_review_fb.db")
    await db.connect()
    try:
        await db.upsert_chat(CID, "ReviewFB")
        await db.set_setting("chat_model", "gpt-6.1-terra")
        await db.set_setting("vision_model", "opencode-go/muse-ember-1.1")

        st = Settings(
            db_path=tmp_path / "v365_art_review_fb.db",
            cliproxy_api_key="cp-key",
            openrouter_api_key="or-key",
            custom_llm_base_url="https://custom.example/v1",
            custom_llm_api_key="custom-key",
        )
        seen_calls: list[tuple[str, bool]] = []

        class _FallbackLLM:
            async def chat_complete(self, messages, **kw):
                mdl = str(kw.get("model") or "")
                seen_calls.append((mdl, bool(kw.get("allow_fallback"))))
                if mdl != "custom/gpt-6.1-terra":
                    raise RuntimeError(f"HTTP 503 on {mdl}: credential_quota")
                return {"content": json.dumps({"do": "send", "say": "норм вышло"})}

        call = await art_review.ask_slavik_about_art(
            db=db,
            llm=_FallbackLLM(),
            settings=st,
            chat={"chat_id": CID, "allow_nsfw": 0},
            author="Embro",
            order="рыцарь",
            remark="небольшая помарка",
            image_part=None,
            can_redo=True,
        )
        assert call.available is True
        assert call.say == "норм вышло"
        assert seen_calls[-1][0] == "custom/gpt-6.1-terra"
        assert all(af is False for _, af in seen_calls[:-1])

        # Invalid JSON from primary model MUST NOT retry next candidate in review_chain
        bad_calls: list[str] = []

        class _BadJsonLLM:
            async def chat_complete(self, messages, **kw):
                bad_calls.append(str(kw.get("model") or ""))
                return {"content": "{bad json"}

        call_bad = await art_review.ask_slavik_about_art(
            db=db,
            llm=_BadJsonLLM(),
            settings=st,
            chat={"chat_id": CID, "allow_nsfw": 0},
            author="Embro",
            order="рыцарь",
            remark="помарка",
            image_part=None,
            can_redo=True,
        )
        assert call_bad.available is False and call_bad.error == "invalid_decision"
        assert len(bad_calls) == 1
    finally:
        await db.close()


def test_slice_sticker_sheet_preserves_rgba_alpha_and_quadrant_colors():
    sheet = Image.new("RGBA", (800, 800), (0, 0, 0, 0))
    dr = ImageDraw.Draw(sheet)
    quadrants = [
        ((200, 200), (225, 45, 45, 255)),
        ((600, 200), (45, 195, 75, 255)),
        ((200, 600), (50, 105, 230, 255)),
        ((600, 600), (235, 190, 45, 255)),
    ]
    for (cx, cy), color in quadrants:
        dr.ellipse((cx - 120, cy - 120, cx + 120, cy + 120), fill=color)
    buf = io.BytesIO()
    sheet.save(buf, format="PNG")

    sliced = slice_sticker_sheet(buf.getvalue(), cols=2, rows=2)
    assert len(sliced) == 4

    seen_centers: list[tuple[int, int, int]] = []
    for idx, wb in enumerate(sliced):
        with Image.open(io.BytesIO(wb)) as wim:
            assert wim.format == "WEBP"
            assert wim.size == (512, 512)
            assert wim.mode == "RGBA"
            arr = np.asarray(wim, dtype=np.uint8)
            # Transparent corners (alpha == 0)
            for cy, cx in ((2, 2), (2, 509), (509, 2), (509, 509)):
                assert arr[cy, cx, 3] == 0, f"Sticker {idx} corner ({cx},{cy}) must be transparent"
            # No opaque black background
            opaque_black = (arr[:, :, 3] > 200) & (arr[:, :, 0] < 20) & (arr[:, :, 1] < 20) & (arr[:, :, 2] < 20)
            assert int(opaque_black.sum()) == 0, f"Sticker {idx} has unexpected opaque black pixels"
            # Center pixel preserves expected quadrant color
            r, g, b, a = (int(v) for v in arr[256, 256])
            assert a > 220
            exp_r, exp_g, exp_b, _ = quadrants[idx][1]
            assert abs(r - exp_r) <= 18 and abs(g - exp_g) <= 18 and abs(b - exp_b) <= 18, (
                f"Quadrant {idx} color mismatch: got {(r, g, b)}, expected {(exp_r, exp_g, exp_b)}"
            )
            seen_centers.append((r, g, b))

    # All 4 quadrant colors remain clearly distinct
    for i in range(4):
        for j in range(i + 1, 4):
            dist = sum(abs(seen_centers[i][k] - seen_centers[j][k]) for k in range(3))
            assert dist > 150


@pytest.mark.asyncio
async def test_ask_slavik_about_art_timeout_and_visual_qa_payload_sizing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    default_timeout = inspect.signature(art_review.ask_slavik_about_art).parameters["timeout"].default
    assert isinstance(default_timeout, (int, float)) and default_timeout >= 90.0

    import slavik_bot.art_pipeline as ap_mod

    recorded_parts: list[tuple[int, int]] = []
    orig_vision_part = ap_mod._vision_part

    def _spy_vision_part(raw: bytes, mime: str, max_side: int = 1536, quality: int = 88) -> dict:
        recorded_parts.append((max_side, quality))
        return orig_vision_part(raw, mime, max_side=max_side, quality=quality)

    monkeypatch.setattr(ap_mod, "_vision_part", _spy_vision_part)

    db = Database(tmp_path / "v365_vqa_sz.db")
    await db.connect()
    try:
        class _LLM:
            async def chat_complete(self, messages, **kw):
                return {
                    "content": json.dumps({
                        "visible_text_count": 0,
                        "transcribed_text": [],
                        "neighbor_preserved": True,
                        "anatomy_observations": [],
                        "ok": True,
                        "severity": "none",
                        "problems": [],
                        "missing_people": [],
                        "unverified_resemblance": [],
                        "repair_hint": "",
                    })
                }

        pipe = ArtPipeline(Settings(db_path=tmp_path / "v365_vqa_sz.db"), db, _LLM(), None)  # type: ignore[arg-type]
        ref_png = _png_bytes(256, 256)

        # Wide 16:9 image triggers zoom_crops -> (1280, 86) main, (1024, 86) zoom crops, (896, 84) refs
        recorded_parts.clear()
        wide_png = _png_bytes(640, 360)
        ok_w, _ = await pipe.visual_qa_check(
            wide_png, "image/png", "scene", "gpt-6.1-terra", False,
            ref_images=[(ref_png, "image/png")], ref_labels=["ref 1"],
        )
        assert ok_w is True
        assert recorded_parts == [(1280, 86), (1024, 86), (1024, 86), (896, 84)]

        # Square image has no zoom_crops -> (1536, 88) main, (896, 84) refs
        recorded_parts.clear()
        sq_png = _png_bytes(512, 512)
        ok_s, _ = await pipe.visual_qa_check(
            sq_png, "image/png", "scene", "gpt-6.1-terra", False,
            ref_images=[(ref_png, "image/png")], ref_labels=["ref 1"],
        )
        assert ok_s is True
        assert recorded_parts == [(1536, 88), (896, 84)]
    finally:
        await db.close()


def test_slice_sticker_sheet_offcenter_light_gray_studio_bg():
    # Off-center +60px-shifted #E8E8E8 (232, 232, 232) 2x2 RGB sheet
    sheet = Image.new("RGB", (800, 800), (232, 232, 232))
    dr = ImageDraw.Draw(sheet)
    quadrants = [
        ((260, 260), (225, 45, 45)),
        ((620, 260), (45, 195, 75)),
        ((260, 620), (50, 105, 230)),
        ((620, 620), (235, 190, 45)),
    ]
    for (cx, cy), color in quadrants:
        dr.ellipse((cx - 110, cy - 110, cx + 110, cy + 110), fill=color)
    buf = io.BytesIO()
    sheet.save(buf, format="PNG")

    sliced = slice_sticker_sheet(buf.getvalue(), cols=2, rows=2)
    assert len(sliced) == 4

    seen_centers: list[tuple[int, int, int]] = []
    for idx, wb in enumerate(sliced):
        with Image.open(io.BytesIO(wb)) as wim:
            assert wim.format == "WEBP"
            assert wim.size == (512, 512)
            assert wim.mode == "RGBA"
            arr = np.asarray(wim, dtype=np.uint8)
            for cy, cx in ((2, 2), (2, 509), (509, 2), (509, 509)):
                assert arr[cy, cx, 3] == 0, f"Sticker {idx} corner ({cx},{cy}) must be transparent"
            r, g, b, a = (int(v) for v in arr[256, 256])
            assert a > 220, f"Sticker {idx} center should be opaque"
            exp_r, exp_g, exp_b = quadrants[idx][1]
            assert abs(r - exp_r) <= 18 and abs(g - exp_g) <= 18 and abs(b - exp_b) <= 18, (
                f"Quadrant {idx} color mismatch: got {(r, g, b)}, expected {(exp_r, exp_g, exp_b)}"
            )
            seen_centers.append((r, g, b))

    for i in range(4):
        for j in range(i + 1, 4):
            assert sum(abs(seen_centers[i][k] - seen_centers[j][k]) for k in range(3)) > 150


@pytest.mark.asyncio
async def test_run_job_skipped_slot_in_place_repair_remaps_scene_and_clean_labels(tmp_path: Path):
    db = Database(tmp_path / "v365_inplace_remap.db")
    await db.connect()
    try:
        await db.upsert_chat(CID, "InPlaceRemap")
        await db.set_setting("visual_qa_enabled", "1")
        await db.set_setting("art_concepts_enabled", "0")
        png1 = _png_bytes(160, 160, (40, 80, 120))
        png2 = _png_bytes(160, 160, (120, 160, 40))
        gen_prompts: list[str] = []

        class _LLM:
            async def chat_complete(self, messages, **kw):
                sk = str(kw.get("session_key") or "")
                if sk == "prompt_master":
                    return {"content": json.dumps({
                        "prompt": "Scene, Medium & Mood: Hero from Image #2 enters tavern from Image 1.",
                        "checklist": ["Hero matches ref"],
                    })}
                if sk.startswith("art_call_"):
                    return {"content": json.dumps({
                        "do": "redo",
                        "mode": "in_place",
                        "fix": "brighten Hero eyes",
                        "refs": [2],
                    })}
                raise AssertionError(f"Unexpected session_key: {sk}")

            async def generate_image(self, prompt, ref_images=None, model=None, edit_mode=False, **kw):
                gen_prompts.append(prompt)
                return (png1 if len(gen_prompts) == 1 else png2), "image/png"

        sender = SimpleNamespace(send_file_safe=AsyncMock(return_value=9501), send_burst=AsyncMock(return_value=[9502]))
        client = SimpleNamespace(get_me=AsyncMock(return_value=SimpleNamespace(id=999, username="slavik_bot")))
        pipe = ArtPipeline(Settings(db_path=tmp_path / "v365_inplace_remap.db"), db, _LLM(), sender)
        pipe._get_chat_roster = AsyncMock(return_value=[])
        pipe._archive_generated_to_chat_gallery = AsyncMock()
        pipe._download_safe_ref_url = AsyncMock(side_effect=[None, (_png_bytes(128, 128, (200, 50, 50)), "image/png")])  # type: ignore[method-assign]
        pipe.visual_qa_check = AsyncMock(side_effect=[  # type: ignore[method-assign]
            (False, "dim eyes || FIX: brighten Hero eyes"),
            (True, ""),
        ])

        job = pipe.spawn_background_art(
            client=client, chat={"chat_id": CID, "allow_nsfw": 0},
            chat_id=CID, reply_to_msg_id=40, user_id=1, user_name="Embro",
            raw_request="герой", ref_urls=["https://ex.org/1.png", "https://ex.org/2.png"],
        )
        await asyncio.gather(*list(pipe._tasks))
        assert job.status == "done", job.error
        assert len(gen_prompts) == 2

        repair_prm = gen_prompts[1]
        assert "Hero from Image #1 enters tavern from unavailable reference (requested slot #1)." in gen_prompts[0]
        assert "tavern" not in repair_prm, "a local repair never repeats the scene"
        assert "Image #3" not in repair_prm
        ref_idx_section = repair_prm.split("REFERENCE INDEX:\n", 1)[1]
        assert "Image #2: original reference (requested slot #2):" in ref_idx_section
        assert "original reference Image #" not in ref_idx_section
        assert "Not provided:" not in ref_idx_section
    finally:
        await db.close()
