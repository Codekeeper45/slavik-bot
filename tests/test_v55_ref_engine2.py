"""v5.5 Ref Engine 2.0 Tests: Separated Caption/OCR/Visual Index, Visual Entity Namespaces,
1-Call Contact-Sheet Pixel Judge & Strict-vs-Creative Honest Refusal Contract.
"""
from __future__ import annotations

import io
import json
import tempfile
from pathlib import Path

from PIL import Image, ImageDraw

from slavik_bot.db import Database
from slavik_bot.memory_engine import MemoryEngine
from slavik_bot.ref_engine import RefEngine, build_contact_sheet_bytes


def _make_png(color: tuple[int, int, int], label: str = "") -> bytes:
    im = Image.new("RGB", (220, 220), color)
    if label:
        d = ImageDraw.Draw(im)
        d.text((14, 90), label, fill=(255, 255, 255))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


async def test_1_ocr_vs_caption_trap_and_contact_sheet():
    """Searching field='ocr_text' MUST find the sticker with on-image text and REJECT caption-only art decoys."""
    with tempfile.TemporaryDirectory() as td:
        db = Database(Path(td) / "ref.db")
        await db.connect()
        try:
            eng = MemoryEngine(db)
            await eng.ensure_schema()
            ref = RefEngine(db, llm=None, memory_engine=eng)
            cid = -1002567

            # Decoy 1: Art post whose Telegram CAPTION has the phrase, but actual image pixels have NO text!
            await ref.index_media_record(
                chat_id=cid,
                source_kind="msg",
                source_ref="9001",
                media_kind="photo",
                caption_text="привет я зая но можно просто зайка",
                ocr_text="",
                visual_desc="арт персонажа в зелёном худи без текста на картинке",
            )
            # True target: Sticker whose actual PIXELS say "привет я зая но можно просто зайка"!
            await ref.index_media_record(
                chat_id=cid,
                source_kind="sticker_pack",
                source_ref="toster_pack:555123",
                media_kind="sticker",
                caption_text="",
                ocr_text="Привет я Зая, но можно просто Зайка",
                visual_desc="стикер с Заей и белой надписью сверху",
            )

            # Strict on-image text search MUST return ONLY the sticker, NEVER the caption-only decoy!
            hits_ocr = await ref.search_media_by_field(
                chat_id=cid, query="привет я зая но можно просто зайка", field="ocr_text"
            )
            assert len(hits_ocr) == 1
            assert hits_ocr[0]["source_kind"] == "sticker_pack"
            assert hits_ocr[0]["source_ref"] == "toster_pack:555123"

            # Contact-sheet Pixel Judge (deterministic offline fallback) catches CAPTION_ONLY_TRAP on tile 1 and EXACT_MATCH on tile 2!
            art_bytes = _make_png((40, 120, 80))
            st_bytes = _make_png((180, 90, 140))
            sheet, valid = build_contact_sheet_bytes([art_bytes, st_bytes])
            assert len(sheet) > 500 and valid == [1, 2]

            judged = await ref.verify_and_select_refs(
                chat_id=cid,
                query="реф заи",
                candidates=[
                    {"source_ref": "msg:9001", "bytes": art_bytes, "caption_text": "привет я зая но можно просто зайка", "ocr_text": ""},
                    {"source_ref": "sticker:555123", "bytes": st_bytes, "caption_text": "", "ocr_text": "Привет я Зая но можно просто Зайка"},
                ],
                precision="strict",
                required_on_image_text="привет я зая но можно просто зайка",
            )
            assert judged["honest_status"] == "verified_exact"
            assert len(judged["exact_matches"]) == 1
            assert judged["exact_matches"][0]["source_ref"] == "sticker:555123"
            assert any(r["verdict"] == "CAPTION_ONLY_TRAP" and r["source_ref"] == "msg:9001" for r in judged["rejected"])
        finally:
            await db.close()


async def test_2_visual_entity_namespaces_and_strict_honest_refusal():
    """Distinguish community_oc vs public_canon; strict mode refuses wrong character with 0 silent substitutions."""
    class _MockVisionLLM:
        async def vision_describe(self, image_bytes, mime_type="image/jpeg", prompt="", model=None):
            assert "Гемма" in prompt and "НЕ ПУТАТЬ" in prompt
            return json.dumps([
                {"tile": 1, "verdict": "WRONG_CHARACTER", "visible_text": "", "reason": "На картинке Зая, а не Гемма"},
                {"tile": 2, "verdict": "FANART_OR_GENDERBEND", "visible_text": "", "reason": "Женская версия вместо канона"},
            ], ensure_ascii=False)

    with tempfile.TemporaryDirectory() as td:
        db = Database(Path(td) / "ent.db")
        await db.connect()
        try:
            eng = MemoryEngine(db)
            await eng.ensure_schema()
            ref = RefEngine(db, llm=_MockVisionLLM(), memory_engine=eng)
            cid = -1002567

            await ref.upsert_visual_entity(
                chat_id=cid,
                slug="gemma_oc",
                name="Гемма",
                aliases="gemma, гемма",
                namespace="community_oc",
                anchor_media_ids=[42],
                must_have="сине-голубая палитра, кристалл, дизайн Геммы чата",
                not_to_confuse_with="Зая (у Заи заячьи уши и другой дизайн)",
            )
            await ref.upsert_visual_entity(
                chat_id=0,
                slug="gemma_canon",
                name="Гемма",
                aliases="gemma",
                namespace="public_canon",
                must_have="официальный канон из внешней франшизы",
            )

            ent_oc = await ref.resolve_visual_entity(cid, "нарисуй гемму", prefer_canon=False)
            ent_canon = await ref.resolve_visual_entity(cid, "нарисуй гемму по канону", prefer_canon=True)
            assert ent_oc is not None and ent_oc["namespace"] == "community_oc" and ent_oc["anchor_media_ids"] == [42]
            assert ent_canon is not None and ent_canon["namespace"] == "public_canon"

            # Strict mode with 2 wrong candidates -> honest refusal, ZERO silent substitution!
            res_strict = await ref.verify_and_select_refs(
                chat_id=cid,
                query="нарисуй гемму",
                candidates=[
                    {"source_ref": "c1", "bytes": _make_png((100, 100, 200))},
                    {"source_ref": "c2", "bytes": _make_png((200, 100, 100))},
                ],
                precision="strict",
            )
            assert res_strict["honest_status"] == "not_found_exact"
            assert res_strict["exact_matches"] == []
            assert res_strict["wrong_characters_caught"] == 2

            # Creative mode -> allows agent creative freedom
            res_cre = await ref.verify_and_select_refs(
                chat_id=cid,
                query="нарисуй гемму креативно",
                candidates=[{"source_ref": "c1", "bytes": _make_png((100, 100, 200))}],
                precision="creative",
            )
            assert res_cre["honest_status"] == "creative_open"
        finally:
            await db.close()
