"""Wave 4 tests: durable art_job_state & art_series_pages, multi-page idempotent restart resume
(preserving job_id and never collapsing shared reply_to_msg_id or double-sending delivered jobs),
panel-by-panel comic page assembly, and live stage telemetry in ArtJob.to_dict()."""
from __future__ import annotations

import asyncio
import io
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from PIL import Image, ImageDraw

from slavik_bot.art_comic_page import assemble_comic_page
from slavik_bot.art_pipeline import ArtPipeline
from slavik_bot.config import Settings
from slavik_bot.db import Database


def _panel_png(color, size=(480, 480)) -> bytes:
    im = Image.new("RGB", size, color)
    dr = ImageDraw.Draw(im)
    dr.rectangle((40, 40, size[0] - 40, size[1] - 40), outline=(255, 255, 255), width=6)
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


@pytest.mark.asyncio
async def test_resume_preserves_multipage_series_and_skips_already_delivered(tmp_path):
    """Three separate comic pages sharing the same reply_to_msg_id MUST all resume with their original job_ids,
    while a 4th page already recorded as 'delivered' in art_job_state MUST NOT be re-spawned (0 double-send)."""
    db = Database(tmp_path / "w4_resume.db")
    await db.connect()
    try:
        cid = -1002008269986
        await db.upsert_chat(cid, "База Бубра")
        await db.update_chat(cid, enabled=1, allow_art=1)
        # Mark page 4 as already delivered in durable art_job_state
        await db.upsert_art_job_state(
            chat_id=cid, job_id="page4done", stage="delivered",
            revision=1, delivered_msg_id=1286982,
        )
        pending_specs = [
            {"kind": "art", "job_id": "page1aaa", "execution_key": f"{cid}:page1aaa:art", "chat_id": cid, "reply_to_msg_id": 1286973, "user_id": 1, "user_name": "Embro", "raw_request": "Стр 1"},
            {"kind": "art", "job_id": "page2bbb", "execution_key": f"{cid}:page2bbb:art", "chat_id": cid, "reply_to_msg_id": 1286973, "user_id": 1, "user_name": "Embro", "raw_request": "Стр 2"},
            {"kind": "art", "job_id": "page3ccc", "execution_key": f"{cid}:page3ccc:art", "chat_id": cid, "reply_to_msg_id": 1286973, "user_id": 1, "user_name": "Embro", "raw_request": "Стр 3"},
            {"kind": "art", "job_id": "page4done", "execution_key": f"{cid}:page4done:art", "chat_id": cid, "reply_to_msg_id": 1286973, "user_id": 1, "user_name": "Embro", "raw_request": "Стр 4"},
        ]
        await db.set_setting("pending_art_jobs", json.dumps(pending_specs, ensure_ascii=False))

        pipe = ArtPipeline(Settings(db_path=tmp_path / "w4_resume.db"), db, NS(), NS())
        spawned: list[tuple[str, str]] = []

        def fake_spawn(**kw):
            spawned.append((kw.get("job_id", ""), kw.get("raw_request", "")))
            return NS(job_id=kw.get("job_id", ""))

        pipe.spawn_background_art = fake_spawn  # type: ignore[method-assign]
        resumed = await pipe.resume_interrupted_jobs(NS())
        assert resumed == 3
        assert spawned == [("page1aaa", "Стр 1"), ("page2bbb", "Стр 2"), ("page3ccc", "Стр 3")]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_art_series_pages_and_job_state_crud_and_erasure(tmp_path):
    db = Database(tmp_path / "w4_series.db")
    await db.connect()
    try:
        cid = -1002008269986
        await db.upsert_chat(cid, "База Бубра")
        await db.upsert_art_series_page(series_id="ny_comic", chat_id=cid, page_index=1, status="delivered", spec_id="s1", delivered_msg_id=1286979)
        await db.upsert_art_series_page(series_id="ny_comic", chat_id=cid, page_index=2, status="delivered", spec_id="s2", delivered_msg_id=1286980)
        await db.upsert_art_series_page(series_id="ny_comic", chat_id=cid, page_index=1, revision=2, status="delivered", spec_id="s1v2", delivered_msg_id=1286999)
        pages = await db.list_art_series_pages("ny_comic")
        assert len(pages) == 3
        assert [p["page_index"] for p in pages] == [1, 1, 2]
        assert pages[0]["revision"] == 2 and pages[0]["delivered_msg_id"] == 1286999

        await db.upsert_art_job_state(chat_id=cid, job_id="j99", stage="rendering")
        active = await db.list_active_art_job_states(cid)
        assert len(active) == 1 and active[0]["job_id"] == "j99" and active[0]["stage"] == "rendering"
        await db.upsert_art_job_state(chat_id=cid, job_id="j99", stage="delivered", delivered_msg_id=1286999)
        assert await db.list_active_art_job_states(cid) == []
        final = await db.get_art_job_state(cid, "j99")
        assert final["stage"] == "delivered" and final["delivered_msg_id"] == 1286999
    finally:
        await db.close()


def test_assemble_comic_page_builds_clean_2x2_and_3panel_grids_with_boxes():
    panels_4 = [_panel_png((180, 60, 60)), _panel_png((60, 160, 60)), _panel_png((60, 80, 190)), _panel_png((200, 170, 50))]
    out_bytes, mime, meta = assemble_comic_page(
        panels_4,
        layout="2x2",
        captions=["Кадр 1: Я НАРИСОВАЛА!", "", "", "Кадр 4: Кому подарок?"],
    )
    assert mime == "image/png"
    assert meta["layout"] == "2x2" and meta["panel_count"] == 4
    assert len(meta["panels"]) == 4
    for p in meta["panels"]:
        x1, y1, x2, y2 = p["box"]
        assert 0.0 <= x1 < x2 <= 1.0 and 0.0 <= y1 < y2 <= 1.0
    with Image.open(io.BytesIO(out_bytes)) as im:
        assert im.size == (meta["width"], meta["height"])
        assert im.width >= 1500 and im.height >= 1500

    # Odd 3-panel in 2x2 grid spans final row cleanly
    out3, _, meta3 = assemble_comic_page(panels_4[:3], layout="2x2")
    assert meta3["panel_count"] == 3
    assert meta3["panels"][2]["box"][2] - meta3["panels"][2]["box"][0] > 0.85


@pytest.mark.asyncio
async def test_live_job_records_stage_director_model_and_durable_delivered_state(tmp_path):
    st = Settings(db_path=tmp_path / "w4_live.db", cliproxy_api_key="k")
    db = Database(st.db_path)
    await db.connect()
    try:
        cid = -100555
        await db.upsert_chat(cid, "TestChat")
        await db.set_setting("visual_qa_enabled", "1")
        await db.set_setting("art_concepts_enabled", "0")
        await db.set_setting("image_model", "gpt-image-2.6")
        await db.set_setting("art_director_model", "gpt-6.3-astra")
        await db.set_setting("art_qa_model", "gpt-6.1-terra")

        class FakeLLM:
            async def chat_complete(self, messages, **kw):
                sk = str(kw.get("session_key") or "")
                if sk == "prompt_master":
                    return {"model": "gpt-6.3-astra", "content": json.dumps({"prompt": "A cat coding.", "cast": ["Cat"], "checklist": ["cat"]})}
                return {"model": "gpt-6.1-terra", "content": json.dumps({"ok": True, "severity": "none", "problems": [], "transcribed_text": [], "visible_text_count": 0})}

            async def generate_image(self, prompt, meta_out=None, **kw):
                if meta_out is not None:
                    meta_out.update(actual_model="gpt-image-2.6", logical_refs_submitted=0, physical_inputs=0)
                return _panel_png((80, 120, 170)), "image/png"

        sender = NS(send_file_safe=AsyncMock(return_value=7777), send_burst=AsyncMock(return_value=[7778]))
        pipe = ArtPipeline(st, db, FakeLLM(), sender)
        pipe._get_chat_roster = AsyncMock(return_value=[])
        pipe._archive_generated_to_chat_gallery = AsyncMock()
        job = pipe.spawn_background_art(
            client=NS(get_me=AsyncMock(return_value=NS(id=999, username="slavik"))),
            chat=await db.get_chat(cid), chat_id=cid, reply_to_msg_id=10, user_id=7, user_name="Embro",
            raw_request="кот программирует", job_id="keep1234",
        )
        await asyncio.gather(*list(pipe._tasks))
        assert job.job_id == "keep1234"
        d = job.to_dict()
        assert d["stage"] == "delivered"
        assert d["director_model"] == "gpt-6.3-astra"
        assert d["qa_status"] == "passed"
        st_row = await db.get_art_job_state(cid, "keep1234")
        assert st_row is not None and st_row["stage"] == "delivered" and st_row["delivered_msg_id"] == 7777
    finally:
        await db.close()
