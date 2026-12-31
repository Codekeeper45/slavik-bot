"""Tests for Dec 20 review fixes: Muse Image 2 502 safety/retry, media_vault split quota,
visual_fragments GE2 tagging, EN/hyphen connections, overlapping archive seams, and prompt budget."""
from __future__ import annotations

import base64
import io
import json
import sqlite3
import tempfile
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image

from slavik_bot import persona, style_coach, visual_fragments as vf
from slavik_bot.art_pipeline import _user_facing_error
from slavik_bot.config import Settings
from slavik_bot.connections import connections
from slavik_bot.db import Database
from slavik_bot.llm import MUSE_IMAGE_SPEC, ImageModelSafetyRefusal, LLMClient, _detect_image_safety_refusal
from slavik_bot.tool_domains.archive_find import find
from slavik_bot.tools import ToolContext, ToolExecutor
from tests.test_v119_archive_find import _arch


def _png() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (32, 32), (30, 120, 220)).save(buf, format="PNG")
    return buf.getvalue()


def test_muse_502_safety_refusal_detected_and_not_truncated():
    raw_msg = "upstream replied with text only: That image request was blocked by the image tool's safety check, so I couldn't generate it."
    reason = _detect_image_safety_refusal(status_code=502, body_text=raw_msg, payload={"error": {"message": raw_msg}})
    assert reason and "safety check" in reason
    txt = _user_facing_error(ImageModelSafetyRefusal("Muse Image 2 отклонил запрос"))
    assert "фильтром безопасности" in txt
    blank = _user_facing_error(RuntimeError("Не удалось нарисовать через Muse Image 2: Muse HTTP 502: upstream replied with text only: "))
    assert "текстом вместо картинки" in blank


@pytest.mark.asyncio
async def test_muse_transient_502_retries_once_on_muse_and_safety_does_not():
    png = _png()
    calls = {"n": 0}

    def transient_then_ok(req: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(502, json={"error": {"message": "temporary upstream timeout"}})
        return httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(png).decode()}]})

    with tempfile.TemporaryDirectory() as td:
        s = Settings(db_path=Path(td) / "x.db", cache_dir=Path(td) / "c", owner_id=1,
                     muse_image_base_url="http://muse.test/v1", muse_image_api_key="m2a-test")
        llm = LLMClient(s)
        await llm._http.aclose()
        llm._http = httpx.AsyncClient(transport=httpx.MockTransport(transient_then_ok))
        data, mime = await llm.generate_image("тест", model=MUSE_IMAGE_SPEC)
        assert data == png and mime == "image/png" and calls["n"] == 2

        scalls = {"n": 0}

        def safety_502(req: httpx.Request) -> httpx.Response:
            scalls["n"] += 1
            return httpx.Response(502, json={"error": {
                "message": "upstream replied with text only: That image request was blocked by the image tool's safety check."
            }})

        await llm._http.aclose()
        llm._http = httpx.AsyncClient(transport=httpx.MockTransport(safety_502))
        with pytest.raises(ImageModelSafetyRefusal):
            await llm.generate_image("запрещённое", model=MUSE_IMAGE_SPEC)
        assert scalls["n"] == 1  # Never wastes time retrying an explicit safety block
        await llm._http.aclose()


@pytest.mark.asyncio
async def test_media_vault_auto_overflow_does_not_block_manual_save(tmp_path: Path):
    db = Database(tmp_path / "mv.db")
    await db.connect()
    try:
        cid = -10077
        await db.upsert_chat(cid, "Test")
        # Insert 155 auto_photo entries directly
        for i in range(155):
            await db.save_media_item(
                chat_id=cid, source_msg_id=i + 1, media_kind="photo",
                title=f"auto {i}", tags="", note="", vision_desc="",
                file_path="", mime_type="image/jpeg", added_by=10, source_kind="auto_photo",
            )
        total, _ = await db.get_chat_vault_stats(cid)
        manual, _ = await db.get_chat_vault_stats(cid, exclude_auto=True)
        assert total == 155 and manual == 0

        ctx = ToolContext(
            client=None, db=db, llm=None, memory=None, quotas=None, sender=None, art=None,
            fish=None, sandbox=None, settings=SimpleNamespace(owner_id=1, db_path=tmp_path / "mv.db"),
            chat={}, chat_id=cid, msg_id=200, sender_id=1, sender_name="Embro",
        )
        ex = ToolExecutor(ctx)
        await ex._check_vault_quota(1024)  # Must succeed despite 155 auto_photo rows
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_connections_supports_english_hyphen_and_all_topics(tmp_path: Path):
    db = Database(tmp_path / "conn.db")
    await db.connect()
    try:
        from slavik_bot.memory_engine.engine import MemoryEngine
        await MemoryEngine(db).ensure_schema()
        cid = -10088
        await db.upsert_chat(cid, "Forum")
        await db.save_message(cid, 1, 10, "A", "", None, "Configuring supabase instances", thread_id=1)
        await db.save_message(cid, 2, 10, "A", "", None, "Купил мини-пк под базу", thread_id=99)
        ctx = SimpleNamespace(db=db, chat_id=cid, thread_id=1)
        res_local = await connections(ctx, "supabase|мини-пк")
        assert res_local["by_term"]["supabase"] == 1 and res_local["by_term"]["мини-пк"] == 0
        res_all = await connections(ctx, "supabase|мини-пк", all_topics=True)
        assert res_all["by_term"]["supabase"] == 1 and res_all["by_term"]["мини-пк"] == 1
    finally:
        await db.close()


def test_archive_find_allows_slightly_overlapping_caption_seam(tmp_path: Path):
    arch = _arch(tmp_path / "seam.db")
    with sqlite3.connect(arch.path) as d:
        d.execute("INSERT INTO utterances VALUES(20,'AAAAAAAAAAA',50.0,51.5,'Кими','bubble',.9,'привет мир')")
        d.execute("INSERT INTO utterances VALUES(21,'AAAAAAAAAAA',51.2,52.0,'Кими','bubble',.9,'дорогой мой')")
    r = find(arch, "мир дорогой", exact_only=True)
    assert r["exact_occurrences"] == 1 and r["rows"][0]["across_lines"] is True


def test_visual_fragments_distance_isolates_ge2_and_rgb():
    ge2_a = vf._GE2_MAGIC + (b"\x00\x00\x80\x3f" + b"\x00\x00\x00\x00" * (vf._GE2_DIM - 1))
    rgb_a = b"\x10" * 132
    assert vf._distance(ge2_a, ge2_a) == 0.0
    assert vf._distance(ge2_a, rgb_a) == 999.0


def test_style_coach_and_static_prompt_budget():
    assert "не существуют" not in style_coach.CHAT_RHYTHM
    assert "заходи сразу в игру" in style_coach.CHAT_RHYTHM
    assert "отдел X" in style_coach.CHAT_RHYTHM
    p = next(x for x in persona.DEFAULT_PERSONAS if x["id"] == "slavik")
    static = persona.build_static_system_prompt(p, {"allow_stickers": 0}, [])
    assert len(static) < 15700, len(static)
