"""Unified Memory Merge & Next-Gen Multi-Variant Visual/Sticker Reference Search Tests (v6.1)."""
from __future__ import annotations

import io
import json
import tempfile
import time
from pathlib import Path
from typing import Any

import pytest
from PIL import Image, ImageDraw

from slavik_bot.db import Database
from slavik_bot.memory import MemoryManager
from slavik_bot.memory_engine import AuthorityTier, MemoryEngine
from slavik_bot.memory_engine.schema import LEGACY_MEMORY_TABLES
from slavik_bot.ref_engine import RefEngine


def _make_png_bytes(color: tuple[int, int, int], size: tuple[int, int] = (200, 200)) -> bytes:
    im = Image.new("RGBA", size, (*color, 255))
    d = ImageDraw.Draw(im)
    d.rectangle([(20, 20), (size[0] - 20, size[1] - 20)], outline=(10, 10, 10, 255), width=4)
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


class _FakeLLM:
    def __init__(self, responses: list[str] | None = None, vision_responses: list[str] | None = None):
        self.responses = list(responses or [])
        self.vision_responses = list(vision_responses or [])
        self.vision_calls = 0

    async def chat_complete(self, messages, **kwargs) -> dict[str, Any]:
        txt = self.responses.pop(0) if self.responses else "{}"
        return {"content": txt, "prompt_tokens": 50, "completion_tokens": 30, "latency_ms": 10}

    async def vision_describe(self, img_bytes: bytes, **kwargs) -> str:
        self.vision_calls += 1
        if self.vision_responses:
            return self.vision_responses.pop(0)
        return "[]"


@pytest.mark.asyncio
async def test_1_zero_legacy_tables_in_fresh_db_and_clean_purge():
    """Fresh DB must NOT create any of the 5 deprecated legacy memory tables; purge drops them if present."""
    with tempfile.TemporaryDirectory() as td:
        db = Database(Path(td) / "clean.db")
        await db.connect()
        try:
            eng = MemoryEngine(db)
            await eng.ensure_schema()
            cur = await db.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            tables = {r["name"] for r in await cur.fetchall()}
            for legacy in LEGACY_MEMORY_TABLES:
                assert legacy not in tables, f"Legacy table {legacy} should NOT exist in fresh DB!"

            # Simulate upgrading an older DB that still had legacy tables + old chatter items
            await db.conn.execute("CREATE TABLE user_dossiers (user_id INTEGER PRIMARY KEY)")
            await db.conn.execute("CREATE TABLE memory_palace (id INTEGER PRIMARY KEY)")
            await db.save_message(-1001, 1, 10, "Embro", "Embir1", None, "hello keep me")
            await eng.upsert_memory_item(chat_id=-1001, family="atomic", kind="fact", subject_user_id=10, statement="stale fact")

            res = await eng.purge_legacy_and_reset_chatter_memory(wipe_memory_items=True)
            assert set(res["dropped_legacy_tables"]) == {"user_dossiers", "memory_palace"}
            cur2 = await db.conn.execute("SELECT COUNT(*) AS c FROM memory_items")
            assert int((await cur2.fetchone())["c"]) == 0
            # Messages MUST remain completely untouched!
            msgs = await db.get_recent_messages(-1001, limit=10)
            assert len(msgs) == 1 and msgs[0]["text"] == "hello keep me"
        finally:
            await db.close()


@pytest.mark.asyncio
async def test_2_unified_memory_writers_soul_portraits_facts_lessons_and_forget():
    """All passive v1 learners (compress, user_facts, portrait, reflect) write canonically to MemoryEngine,
    render richly in recall_system1, and are completely erased+fenced by forget_user."""
    with tempfile.TemporaryDirectory() as td:
        db = Database(Path(td) / "unified.db")
        await db.connect()
        try:
            await db.upsert_chat(-1002, "Unified Chat", "group", "")
            eng = MemoryEngine(db)
            await eng.ensure_schema()
            for i in range(1, 7):
                await db.save_message(-1002, i, 777, "Алиса", "alice_dev", None, f"Пишу на Rust и люблю Factorio сообщение {i}")

            llm = _FakeLLM(responses=[
                # 1. user_facts JSON
                '["Пишет на Rust", "Любит Factorio"]',
                # 2. portrait JSON
                json.dumps({
                    "portrait": "Острая на язык технарь, обожает оптимизацию в Rust и ночные заводы в Factorio.",
                    "debate_style": "Давит бенчмарками и фактами.",
                    "dynamic_note": "Подшучиваем про сборки ядра.",
                    "respect": 6, "trust": 5, "friction": 1,
                }, ensure_ascii=False),
                # 3. reflection JSON
                json.dumps({
                    "worth_saving": True, "scope": "global", "episode_type": "correction",
                    "situation": "Embro указал на дубль памяти",
                    "lesson": "Держать все факты, портреты и уроки строго в одном каноническом движке.",
                    "salience": 9,
                }, ensure_ascii=False),
            ])
            mm = MemoryManager(db, llm, memory_engine=eng)

            assert await mm.maybe_update_user_facts(-1002, 777, "Алиса", "alice_dev", force=True)
            assert await mm.maybe_update_person_portrait(-1002, 777, "Алиса", "alice_dev", force=True)
            ref_row = await mm.maybe_reflect_episode(
                chat_id=-1002, sender_id=1, sender_name="Embro",
                trigger_text="запомни урок: не плоди дубли памяти",
                bot_reply="принял", recent_msgs=[], is_owner=True, owner_id=1, force=True,
            )
            assert ref_row is not None and ref_row["chat_id"] == 0

            # System 1 recall must render BOTH warm HuntYourMind portrait + facts AND global lesson in world snapshot!
            s1 = await eng.recall_system1(
                chat_id=-1002, query="Rust Factorio", sender_id=777, focused_user_ids=[777], owner_id=1
            )
            assert "Алиса" in s1.rendered_dynamic_block
            assert "Манера:" in s1.rendered_dynamic_block
            assert "Пишет на Rust" in s1.rendered_dynamic_block
            assert "каноническом движке" in s1.stable_world_block

            # System 2 consolidation deduplicates & synthesizes edges cleanly
            c_res = await eng.consolidate_chat_system2(-1002)
            assert c_res["ok"] is True

            # Full forget_user wipes facts + portrait + aliases + blocks stale re-ingestion!
            rcpt = await eng.forget_user(chat_id=-1002, user_id=777, all_chats=False)
            assert rcpt["erased_items"] >= 3
            assert await eng.get_user_portrait(-1002, 777) is None
            assert await eng.get_active_facts_for_user(-1002, 777) == []
            # Pre-cutoff write must be blocked by erasure fence
            blocked = await eng.upsert_memory_item(
                chat_id=-1002, family="atomic", kind="fact", subject_user_id=777,
                statement="old leaked fact", authored_at=time.time() - 60,
            )
            assert blocked.get("rejected") == "erasure_fence"
        finally:
            await db.close()


@pytest.mark.asyncio
async def test_3_deep_visual_search_finds_multiple_variants_and_rejects_caption_decoy():
    """Upgraded RefEngine.deep_visual_search must return ALL matching sticker variants (e.g., BOTH
    the original and newer Zaya sticker), reject caption-only photo decoys, index into media_ocr_index,
    and write deterministic files into /workspace/found_refs/."""
    with tempfile.TemporaryDirectory() as td:
        td_p = Path(td)
        db = Database(td_p / "ref.db")
        await db.connect()
        try:
            eng = MemoryEngine(db)
            await eng.ensure_schema()

            img_v1 = _make_png_bytes((240, 210, 220))  # variant 1 (newer sticker)
            img_v2 = _make_png_bytes((190, 220, 250))  # variant 2 (more original sticker)
            img_sib = _make_png_bytes((220, 240, 200))  # sibling sticker (wrong text)
            img_decoy = _make_png_bytes((255, 180, 120))  # caption-only art decoy

            llm = _FakeLLM(vision_responses=[
                # Sheet scan: finds BOTH variant 1 (#2) AND variant 2 (#95), plus ignores unrelated
                json.dumps([
                    {"tile": 1, "match_strength": "exact", "visible_text": "Я Зая, но можно просто Зайка", "style_note": "современный стикер в сейлор-фуку с морковкой"},
                    {"tile": 2, "match_strength": "exact", "visible_text": "Привет, я Зая, но можно просто Зайка", "style_note": "более оригинальный старый арт-стикер с полной фразой"},
                ], ensure_ascii=False),
                # Final high-res judge across [1]=v1, [2]=v2, [3]=decoy photo
                json.dumps([
                    {"tile": 1, "verdict": "EXACT_MATCH", "visible_text": "Я Зая, но можно просто Зайка", "style_note": "новая версия с морковкой", "reason": "точная надпись на пикселях"},
                    {"tile": 2, "verdict": "EXACT_MATCH", "visible_text": "Привет, я Зая, но можно просто Зайка", "style_note": "более оригинальная версия с полной фразой", "reason": "точная полная фраза на пикселях"},
                    {"tile": 3, "verdict": "CAPTION_ONLY_TRAP", "visible_text": "", "style_note": "арт без текста", "reason": "текст только в подписи Telegram, на картинке пусто"},
                ], ensure_ascii=False),
            ])
            ref = RefEngine(db, llm, eng)
            ws_dir = td_p / "workspace"
            ws_dir.mkdir()

            res = await ref.deep_visual_search(
                client=None,
                chat_id=-1002567687026,
                query="Зая",
                on_image_text="привет я зая но можно просто зайка",
                workspace_dir=ws_dir,
                local_pack_items=[
                    {"pack_short": "zaya_by_embro", "pack_title": "Зая", "index": 2, "doc_id": 1002, "bytes": img_v1},
                    {"pack_short": "zaya_orig", "pack_title": "Зая Ориг", "index": 1, "doc_id": 2001, "bytes": img_v2},
                    {"pack_short": "zaya_by_embro", "pack_title": "Зая", "index": 8, "doc_id": 1008, "bytes": img_sib},
                ],
                extra_media_candidates=[
                    {"source_kind": "msg", "msg_id": 629149, "label": "chat_msg #629149", "caption_text": "привет я зая но можно просто зайка", "bytes": img_decoy},
                ],
            )
            assert res["ok"] is True
            assert len(res["exact_matches"]) == 2
            assert {m["doc_id"] for m in res["exact_matches"]} == {1002, 2001}
            assert len(res["caption_traps_caught"]) == 1
            assert res["caption_traps_caught"][0]["msg_id"] == 629149
            assert res["comparison_sheet_path"] == "/workspace/found_refs/_comparison_sheet.jpg"
            assert (ws_dir / "found_refs" / "_comparison_sheet.jpg").is_file()
            for em in res["exact_matches"]:
                rel = em["workspace_path"].replace("/workspace/", "")
                assert (ws_dir / rel).is_file()

            # Verify discovered stickers were indexed in media_ocr_index for instant future lookups!
            ocr_hits = await ref.search_media_by_field(
                chat_id=-1002567687026, query="просто зайка", field="ocr_text", media_kind="sticker"
            )
            assert len(ocr_hits) == 2
        finally:
            await db.close()
