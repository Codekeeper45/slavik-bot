"""v31.2 (Embro, 20.12): Muse Image 2 after the GPT Image limit, exact counts for chat analysis,
cold-start is not token burn, Slavik himself decides what goes into a quote."""

import asyncio
import base64
import io
import json
import re
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
from PIL import Image

from slavik_bot.analysis_jobs import counts
from slavik_bot.art_pipeline import ArtJob, ArtPipeline
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.llm import MUSE_IMAGE_SPEC, LLMClient
from slavik_bot.pricing import evaluate_turn_anomalies
from slavik_bot.quotas import QuotaManager, today_str

OWNER = 1529155574
CHAT = -1001
ROOT = Path(__file__).resolve().parent.parent


def _png() -> bytes:
    im = Image.new("RGB", (32, 32))
    im.putdata([(x * 8, y * 8, 90) for y in range(32) for x in range(32)])
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


async def _quota_env(td: str, *, user_art: int = 1, user_msg: int = 10, chat_art: int = 0):
    db = Database(Path(td) / "q.db")
    await db.connect()
    await db.upsert_chat(CHAT, title="T", chat_type="group")
    await db.update_chat(CHAT, enabled=1, user_daily_art_limit=user_art, user_daily_msg_limit=user_msg,
                         daily_art_limit=chat_art, daily_msg_limit=0, art_cooldown_sec=0,
                         dynamic_limits_enabled=0, strict_hard_limits=1)
    qm = QuotaManager(db, owner_id=OWNER)
    return db, qm


async def _msgs(qm, uid: int, n: int):
    for _ in range(n):
        assert (await qm.check_and_consume(CHAT, uid, "msg")).allowed


def test_muse_after_personal_limit_while_messages_last():
    async def run():
        with tempfile.TemporaryDirectory() as td:
            db, qm = await _quota_env(td, user_art=1, user_msg=3)
            qm.muse_image_ready = True
            await _msgs(qm, 7, 1)
            first = await qm.check_and_consume(CHAT, 7, "art", allow_muse=True)
            assert first.allowed and first.engine == ""
            second = await qm.check_and_consume(CHAT, 7, "art", allow_muse=True)
            assert second.allowed and second.engine == "muse", second
            assert "Muse Image 2" in second.detail and "осталось 2" in second.detail
            usage = await db.get_user_daily_usage(today_str(), CHAT, 7)
            assert usage["art_used"] == 1 and usage["msg_used"] == 1  # Muse spends neither limit
            hint = await qm.format_compact_quota_hint(CHAT, 7)
            assert "арты 1/1 (дальше рисует Muse Image 2)" in hint, hint
            status = await qm.format_user_status_plain(CHAT, 7, "Вася") if hasattr(qm, "format_user_status_plain") else ""
            assert not status or "Muse Image 2" in str(status)
            # The turn that spends the last message may still draw (its own message is already counted)
            await _msgs(qm, 7, 2)
            last = await qm.check_and_consume(CHAT, 7, "art", allow_muse=True)
            assert last.allowed and last.engine == "muse" and "осталось 0" in last.detail
            # Past the message cap (Embro lowered it): no Muse, a refusal that names only this person's limit
            await db.update_chat(CHAT, user_daily_msg_limit=2)
            third = await qm.check_and_consume(CHAT, 7, "art", allow_muse=True)
            assert not third.allowed and third.engine == "" and third.reason == "user_daily_art_limit"
            assert "у этого человека" in third.detail
            await db.close()
    asyncio.run(run())


def test_muse_after_chat_limit_and_off_without_key_or_permission():
    async def run():
        with tempfile.TemporaryDirectory() as td:
            db, qm = await _quota_env(td, user_art=5, user_msg=5, chat_art=1)
            qm.muse_image_ready = True
            await _msgs(qm, 8, 1)
            assert (await qm.check_and_consume(CHAT, 8, "art", allow_muse=True)).engine == ""
            q = await qm.check_and_consume(CHAT, 9, "art", allow_muse=True)
            assert q.allowed and q.engine == "muse" and "по чату" in q.detail
            # Sticker packs, sandbox and commands do not ask for Muse
            assert not (await qm.check_and_consume(CHAT, 9, "art")).allowed
            qm.muse_image_ready = False
            q2 = await qm.check_and_consume(CHAT, 9, "art", allow_muse=True)
            assert not q2.allowed and q2.reason == "chat_daily_art_limit"
            assert "Muse" not in await qm.format_compact_quota_hint(CHAT, 8)
            await db.close()
    asyncio.run(run())


def test_muse_engine_reaches_image_model_and_gateway():
    async def run():
        pipe = SimpleNamespace(db=SimpleNamespace(get_setting=lambda *a: asyncio.sleep(0, result="gpt-image-2.6")),
                               settings=SimpleNamespace(default_image_model="gpt-image-2.6"))
        assert await ArtPipeline._image_model_for(pipe, SimpleNamespace(engine="muse"), {}) == MUSE_IMAGE_SPEC
        assert await ArtPipeline._image_model_for(pipe, SimpleNamespace(engine=""), {}) == "gpt-image-2.6"
        assert "engine" in ArtJob.__dataclass_fields__

        png = _png()
        seen: dict = {}

        def handler(req: httpx.Request) -> httpx.Response:
            seen["url"] = str(req.url)
            seen["auth"] = req.headers.get("authorization")
            seen["body"] = json.loads(req.content)
            return httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(png).decode()}]})

        with tempfile.TemporaryDirectory() as td:
            s = Settings(db_path=Path(td) / "x.db", cache_dir=Path(td) / "c", owner_id=OWNER,
                         muse_image_base_url="http://muse.test/v1", muse_image_api_key="m2a-test")
            llm = LLMClient(s)
            await llm._http.aclose()
            llm._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
            refs = [(png, "image/png")] * 6
            data, mime = await llm.generate_image("кот в шляпе", ref_images=refs, model=MUSE_IMAGE_SPEC, aspect_ratio="16:9")
            assert data == png and mime == "image/png"
            assert seen["url"] == "http://muse.test/v1/images/generations" and seen["auth"] == "Bearer m2a-test"
            b = seen["body"]
            assert b["model"] == "muse-image" and b["size"] == "16:9" and b["response_format"] == "b64_json"
            assert len(b["image"]) == 4 and b["image"][0].startswith("data:image/")

            llm._http = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(502, json={"error": {"message": "upstream down"}})))
            try:
                await llm.generate_image("кот", model=MUSE_IMAGE_SPEC)
                raise AssertionError("must fail")
            except RuntimeError as e:
                assert "Muse" in str(e) and "502" in str(e)
            await llm._http.aclose()
    asyncio.run(run())


def test_cold_start_is_not_token_burn():
    # 17 of 205 turns (18-20.12) were flagged only for a fresh cache: one round, nothing reread
    flags, _, _ = evaluate_turn_anomalies(prompt_tokens=30_000, cached_tokens=0, completion_tokens=60,
                                          total_ms=9000, llm_ms=8000, llm_rounds=1)
    assert "token_burn" not in flags, flags
    # The same prompt reread uncached over 5 rounds is still burn
    flags, _, _ = evaluate_turn_anomalies(prompt_tokens=150_000, cached_tokens=0, completion_tokens=60,
                                          total_ms=30000, llm_ms=25000, llm_rounds=5, tool_calls_count=4)
    assert "token_burn" in flags, flags


def test_analysis_counts_are_exact():
    async def run():
        with tempfile.TemporaryDirectory() as td:
            db = Database(Path(td) / "a.db")
            await db.connect()
            rows = [(1, i, time.time(), 10 + i % 3, f"user{10 + i % 3}", "", None, "t", "", "", 0, 0,
                     (1.0 if i % 2 else -1.0), ("смешно" if i % 2 else "мимо")) for i in range(1, 31)]
            rows.append((1, 99, time.time(), 0, "Slavik", "", None, "t", "", "", 1, 0, 1.0, "смешно"))
            await db.conn.executemany("INSERT INTO analysis_rows VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
            await db.conn.commit()
            c = await counts(db, 1)
            assert sum(p["n"] for p in c["people"]) == 30
            assert {lab["label"]: lab["n"] for lab in c["labels"]} == {"смешно": 15, "мимо": 15}
            assert c["people"][0]["positive"] >= c["people"][-1]["positive"]
            await db.close()
    asyncio.run(run())


def test_slavik_decides_quotes_himself():
    src = (ROOT / "slavik_bot" / "tg_client.py").read_text()
    flags = re.findall(r"auto_collapse=(\w+)", src)
    assert flags.count("False") >= 2 and "True" not in flags, flags
    persona = (ROOT / "slavik_bot" / "persona.py").read_text()
    assert "Свернуть ли в цитату, решаешь сам" in persona
    assert "сворачивается автоматически" not in persona
