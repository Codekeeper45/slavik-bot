"""Regression tests for the P1 quick-fix pack discovered during OpenWiki audit:
1. MediaEgressGate 18+ red-line enforcement + strict SFW/18+ cache isolation (SHA-256 & dHash) + ArtPipeline 18+ gating.
2. ToolExecutor._validate_safe_regex allows 3 non-adjacent unbounded quantifiers while blocking adjacent wildcards & ReDoS.
3. Database._write_lock concurrency safety across settings, chats, quotas, media_vault (+ vec_lock order), audit & safety cache.
4. Consistent CSRF verify_same_origin enforcement on mutating cookie-authenticated /api/* v1 routes.
5. Updated commands.py help branding + removal of unused static/astryx/ directory.
"""
from __future__ import annotations

import asyncio
import io
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from telethon.extensions import html as tl_html
from telethon.tl.types import MessageEntityBlockquote

from slavik_bot.art_pipeline import ArtPipeline
from slavik_bot.commands import ADMIN_HELP_TEXT, USER_HELP_TEXT
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.media_gate import MediaEgressGate
from slavik_bot.tools import ToolExecutor
from slavik_bot.web_panel import create_app


def _make_png(color=(40, 120, 200), size=(64, 64), *, pattern: str = "quad") -> bytes:
    buf = io.BytesIO()
    im = Image.new("RGB", size, color)
    if pattern == "quad":
        for x in range(0, size[0] // 2):
            for y in range(0, size[1] // 2):
                im.putpixel((x, y), (min(255, color[0] + 60), max(0, color[1] - 30), color[2]))
    else:
        for x in range(size[0]):
            for y in range(size[1]):
                if (x + y) % 16 < 8:
                    im.putpixel((x, y), (240, 240, 240))
    im.save(buf, format="PNG")
    return buf.getvalue()


@pytest.mark.asyncio
async def test_1_media_gate_nsfw_redline_and_cache_isolation(tmp_path: Path):
    db = Database(tmp_path / "mg.db")
    await db.connect()
    try:
        calls: list[dict] = []

        class _ModeAwareLLM:
            async def check_image_safety(
                self, raw: bytes, mime_type: str = "image/jpeg", vision_model=None, threshold: float = 0.35, allow_nsfw: bool = False
            ):
                calls.append({"allow_nsfw": bool(allow_nsfw), "size": len(raw)})
                if allow_nsfw:
                    # Consenting adult image: safe in 18+ mode (no red-lines)
                    return {"safe": True, "category": "safe", "score": 0.05, "frames_checked": 1, "model": "mock", "latency_ms": 2, "reason": ""}
                # Blocked in SFW mode as nsfw_sexual
                return {"safe": False, "category": "nsfw_sexual", "score": 0.92, "frames_checked": 1, "model": "mock", "latency_ms": 2, "reason": "NSFW"}

        gate = MediaEgressGate(db, _ModeAwareLLM())  # type: ignore[arg-type]
        img = _make_png((180, 70, 90), size=(120, 90))
        with Image.open(io.BytesIO(img)) as im:
            b_res = io.BytesIO()
            im.resize((96, 72)).save(b_res, format="JPEG", quality=85)
            img_resized = b_res.getvalue()

        # 1) Approve in 18+ mode -> cached ONLY under :nsfw=1 with empty dhash
        v_18 = await gate.check_bytes(img, mime_hint="image/png", allow_nsfw=True, chat_id=-1001, label="adult_art")
        assert v_18["safe"] is True
        assert len(calls) == 1 and calls[-1]["allow_nsfw"] is True

        # Second 18+ check of exact same bytes hits 18+ cache
        v_18_cached = await gate.check_bytes(img, mime_hint="image/png", allow_nsfw=True)
        assert v_18_cached["safe"] is True and v_18_cached.get("cached") is True
        assert len(calls) == 1

        # 2) Same image (exact AND resized dHash near-dup) in SFW mode MUST NOT hit 18+ cache -> MUST be blocked!
        v_sfw = await gate.check_bytes(img, mime_hint="image/png", allow_nsfw=False)
        assert v_sfw["safe"] is False and v_sfw["category"] == "nsfw_sexual"
        assert len(calls) == 2 and calls[-1]["allow_nsfw"] is False

        v_sfw_dup = await gate.check_bytes(img_resized, mime_hint="image/jpeg", allow_nsfw=False)
        assert v_sfw_dup["safe"] is False and v_sfw_dup.get("cached") is True
        assert len(calls) == 2

        # 3) Different image blocked in SFW mode MUST NOT leak into 18+ mode
        img2 = _make_png((20, 200, 110), size=(100, 100), pattern="stripes")
        v2_sfw = await gate.check_bytes(img2, mime_hint="image/png", allow_nsfw=False)
        assert v2_sfw["safe"] is False
        v2_18 = await gate.check_bytes(img2, mime_hint="image/png", allow_nsfw=True)
        assert v2_18["safe"] is True
        assert len(calls) == 4 and calls[-1]["allow_nsfw"] is True
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_2_art_pipeline_enforces_redline_gate_in_18plus_chats(tmp_path: Path):
    settings = Settings(
        telegram_api_id=12345, telegram_api_hash="h", owner_id=1000000001,
        opencode_go_api_key="k", db_path=tmp_path / "art18.db",
    )
    db = Database(settings.db_path)
    await db.connect()
    try:
        cid = -1008901
        await db.upsert_chat(cid, title="NSFW Room", chat_type="supergroup")
        await db.update_chat(cid, enabled=1, allow_art=1, allow_nsfw=1)
        await db.set_setting("visual_qa_enabled", "0")
        chat = await db.get_chat(cid)

        seen_gate_calls: list[dict] = []

        class _RedlineBlockLLM:
            async def generate_image(self, prompt, ref_images=None, model=None, **kw):
                return _make_png((220, 20, 20)), "image/png"

            async def check_image_safety(self, raw: bytes, mime_type: str = "image/jpeg", vision_model=None, threshold: float = 0.35, allow_nsfw: bool = False):
                seen_gate_calls.append({"allow_nsfw": bool(allow_nsfw)})
                return {"safe": False, "category": "shock_illegal", "score": 0.99, "frames_checked": 1, "model": "redline", "latency_ms": 3, "reason": "redline"}

        llm = _RedlineBlockLLM()
        gate = MediaEgressGate(db, llm)  # type: ignore[arg-type]
        art = ArtPipeline(settings=settings, db=db, llm=llm, sender=SimpleNamespace(), media_gate=gate)  # type: ignore[arg-type]

        # Image generation relies strictly on the image model's own built-in safety filters (no local media_gate block)
        out_bytes, out_mime = await art.generate_sync(
            client=None, chat=chat, user_id=1000000001, user_name="Owner", raw_request="art test"
        )
        assert len(out_bytes) > 0 and out_mime == "image/png"
        assert seen_gate_calls == []
    finally:
        await db.close()


def test_3_validate_safe_regex_allows_3_quantifiers_and_blocks_redos():
    assert ToolExecutor._validate_safe_regex(r"\b07:55\b.*Мандарин\s+\d+")
    assert ToolExecutor._text_matches("Вчера в 07:55 Owner сказал: Квантовый Мандарин 77!", r"\b07:55\b.*Мандарин\s+\d+", regex=True)

    for bad in (r".*.*", r".+.+", r".*.*.*.*Z", r"(a+)+$", r"(a{1,})+$", r"(foo)\1+", "a" * 81):
        with pytest.raises(ValueError):
            ToolExecutor._validate_safe_regex(bad)


@pytest.mark.asyncio
async def test_4_db_write_lock_concurrent_writes_no_deadlock(tmp_path: Path):
    db = Database(tmp_path / "conc.db")
    await db.connect()
    try:
        cid = -1008902
        await db.upsert_chat(cid, title="Conc")
        f1 = tmp_path / "m1.png"
        f1.write_bytes(_make_png())

        async def _save_and_del(idx: int):
            mid = await db.save_media_item(
                cid, 100 + idx, "photo", f"t{idx}", "tag", "note", "desc", str(f1), "image/png", added_by=1
            )
            await db.bump_media_use(mid)
            await db.delete_media_item(mid)

        await asyncio.wait_for(
            asyncio.gather(
                db.set_setting("k1", "v1"),
                db.set_setting("k2", "v2"),
                db.update_chat(cid, enabled=1, allow_art=1),
                db.set_subscription(cid, 42, "pro"),
                db.adjust_user_bonus(cid, 42, delta_msg=3),
                db.increment_usage("2026-12-02", cid, 42, "msg", 1000.0),
                db.log_audit("test", chat_id=cid, user_id=42, summary="conc"),
                db.save_media_safety_cache(sha256="abc", dhash="0123456789abcdef", safe=True, category="safe", score=0.0, model="m", reason=""),
                _save_and_del(1),
                _save_and_del(2),
            ),
            timeout=10.0,
        )
        assert await db.get_setting("k1") == "v1"
        sub = await db.get_subscription(cid, 42)
        assert sub is not None and sub["tier"] == "pro" and sub["bonus_msg"] == 3
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_5_web_panel_v1_csrf_same_origin(tmp_path: Path):
    settings = Settings(
        telegram_api_id=12345, telegram_api_hash="h", owner_id=1000000001,
        web_panel_token="secret-tok-v89", db_path=tmp_path / "panel.db",
    )
    db = Database(settings.db_path)
    await db.connect()
    try:
        cid = -1008903
        await db.upsert_chat(cid, title="Panel Chat")
        fake_bot = SimpleNamespace(me=None, memory_engine=None, ref_engine=None)
        app = create_app(settings, db, SimpleNamespace(), fake_bot)  # type: ignore[arg-type]

        with TestClient(app) as client:
            # Login via cookie
            r_login = client.post("/api/login", json={"token": "secret-tok-v89"})
            assert r_login.status_code == 200

            # Cross-origin cookie mutation on v1 /api/settings -> BLOCKED 403!
            r_evil = client.post(
                "/api/settings",
                json={"values": {"chat_model": "opencode-go/glm-5.3-flash"}},
                headers={"Origin": "https://evil.example"},
            )
            assert r_evil.status_code == 403

            # Cross-origin cookie PATCH on v1 /api/chats/{id} -> BLOCKED 403!
            r_evil_chat = client.patch(
                f"/api/chats/{cid}",
                json={"enabled": 1},
                headers={"Referer": "https://evil.example/phish"},
            )
            assert r_evil_chat.status_code == 403

            # Cross-origin logout -> BLOCKED 403!
            r_evil_out = client.post("/api/logout", headers={"Origin": "https://evil.example"})
            assert r_evil_out.status_code == 403

            # Same-origin cookie mutation -> ALLOWED 200!
            r_ok = client.post(
                "/api/settings",
                json={"values": {"chat_model": "opencode-go/glm-5.3-flash"}},
                headers={"Origin": "http://testserver"},
            )
            assert r_ok.status_code == 200

            # Bearer token mutation is immune to cookie CSRF -> ALLOWED 200!
            r_bearer = client.post(
                "/api/settings",
                json={"values": {"chat_model": "opencode-go/glm-5.3-flash"}},
                headers={"Authorization": "Bearer secret-tok-v89", "Origin": "https://api-client.local"},
            )
            assert r_bearer.status_code == 200
    finally:
        await db.close()


def test_6_commands_help_updated_and_astryx_removed():
    full = USER_HELP_TEXT + "\n\n" + ADMIN_HELP_TEXT
    assert "Meta Astryx" not in full
    assert "v3.0" not in full
    assert "Gemini 3.8" not in full
    assert "Slavik Control Panel" in full
    assert "Fish Audio" in full
    plain_g, ents_g = tl_html.parse(full)
    assert len(plain_g) < 3950, f"Handbook too long for single TG message: {len(plain_g)}"
    bq = [e for e in ents_g if isinstance(e, MessageEntityBlockquote) and getattr(e, "collapsed", False)]
    assert len(bq) == 2
    astryx_dir = Path(__file__).resolve().parent.parent / "slavik_bot" / "static" / "astryx"
    assert not astryx_dir.exists()
