"""Tests for v6.0 Ultra Mode (Eq. 2 Graph + Local Static Dense), System 2 Consolidation, Artifacts & Verified Use."""
from __future__ import annotations

import io
import json
import shutil
from pathlib import Path

import pytest
from PIL import Image, ImageDraw, ImageFont

from slavik_bot.db import Database
from slavik_bot.memory_engine import AuthorityTier, MemoryEngine
from slavik_bot.memory_engine.local_dense import LocalStaticDenseIndex
from slavik_bot.persona import DEFAULT_PERSONAS, build_static_system_prompt
from slavik_bot.ref_engine import extract_ocr_text_local
from slavik_bot.tools import TOOL_SCHEMAS


@pytest.mark.asyncio
async def test_ultra_mode_graph_suppression_survives_consolidation_and_local_dense(tmp_path: Path):
    db = Database(tmp_path / "v60.db")
    await db.connect()
    dense = LocalStaticDenseIndex()
    eng = MemoryEngine(db, local_dense=dense)
    await eng.ensure_schema()

    cid = -100555666
    try:
        await db.upsert_chat(cid, "Ultra Test", "supergroup")
        await db.update_chat(cid, enabled=1)
        await eng.set_policy(cid, mode="ultra")

        r1 = await eng.upsert_memory_item(
            chat_id=cid, family="atomic", subject_user_id=501, speaker_user_id=501,
            statement="Дима настраивает Kubernetes кластер на Kubik ARM64",
            associative_cues=["kubernetes", "kubik", "arm64", "кластер"],
            authority_tier=int(AuthorityTier.EXPLICIT_SELF_CONFIRMATION),
        )
        r2 = await eng.upsert_memory_item(
            chat_id=cid, family="atomic", subject_user_id=501, speaker_user_id=501,
            statement="Дима перенёс мониторинг Prometheus на отдельный порт 9095",
            associative_cues=["prometheus", "мониторинг", "kubik"],
            authority_tier=int(AuthorityTier.EXPLICIT_SELF_CONFIRMATION),
        )
        r3 = await eng.upsert_memory_item(
            chat_id=cid, family="atomic", subject_user_id=502, speaker_user_id=502,
            statement="Оля печёт круассаны по воскресеньям",
            associative_cues=["круассаны", "выпечка"],
            authority_tier=int(AuthorityTier.EXPLICIT_SELF_CONFIRMATION),
        )

        # System 2 zero-LLM consolidation creates shared_specific_entity edge between r1 & r2 (same subject & cue 'kubik')
        c1 = await eng.consolidate_chat_system2(cid)
        assert c1["ok"] is True
        assert c1["edges_added"] >= 1

        # Ultra recall for Kubernetes surfaces r1 directly and r2 via Eq. 2 graph pointer!
        s1 = await eng.recall_system1(chat_id=cid, query="Kubernetes кластер", sender_id=501)
        assert any(f["id"] == r1["id"] for f in s1.facts_situations)
        assert any(g["id"] == r2["id"] for g in s1.graph_pointers)
        assert not any(g["id"] == r3["id"] for g in s1.graph_pointers)

        # Suppress that edge persistently -> re-running consolidate_chat_system2 MUST NOT resurrect it!
        cur_e = await db.conn.execute("SELECT id FROM memory_edges WHERE chat_id = ? LIMIT 1", (cid,))
        eid = int((await cur_e.fetchone())["id"])
        async with db._write_lock:
            await db.conn.execute(
                "UPDATE memory_edges SET suppressed_by_admin = 1, suppress_reason = 'admin_mute' WHERE id = ?",
                (eid,),
            )
            await db.conn.commit()

        await eng.consolidate_chat_system2(cid)
        cur_chk = await db.conn.execute("SELECT suppressed_by_admin FROM memory_edges WHERE id = ?", (eid,))
        assert int((await cur_chk.fetchone())["suppressed_by_admin"]) == 1

        s1_after = await eng.recall_system1(chat_id=cid, query="Kubernetes кластер", sender_id=501)
        assert not any(g["id"] == r2["id"] for g in s1_after.graph_pointers)

        # LocalStaticDenseIndex pure-NumPy cosine + encoder_id mismatch isolation
        idx_a = LocalStaticDenseIndex(encoder_id="enc_a_v1")
        idx_b = LocalStaticDenseIndex(encoder_id="enc_b_v2")
        assert idx_a.encoder_id != idx_b.encoder_id
        idx_a.build_chat_matrix(cid, 1, [(1, "нейросеть трансформер внимание"), (2, "рецепт борща свекла")])
        hits = idx_a.score_chat(cid, "трансформеры и нейросети", top_k=2)
        assert hits and hits[0][0] == 1 and hits[0][1] > 0.25
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_artifact_versions_and_verified_use_idempotency(tmp_path: Path):
    db = Database(tmp_path / "art.db")
    await db.connect()
    eng = MemoryEngine(db)
    await eng.ensure_schema()

    cid = -100777888
    try:
        # 1. Artifact versioning increments cleanly and returns exact saved recipe_code
        v1 = await eng.record_artifact_version(
            chat_id=cid, artifact_key="sales_chart", file_path="/workspace/sales_chart.png",
            recipe_code="import matplotlib.pyplot as plt\nplt.plot([1,2,3])", msg_id=101,
        )
        v2 = await eng.record_artifact_version(
            chat_id=cid, artifact_key="sales_chart", file_path="/workspace/sales_chart_v2.png",
            recipe_code="import matplotlib.pyplot as plt\nplt.bar([1,2,3], [4,5,6])", msg_id=102,
        )
        assert v1["version_num"] == 1
        assert v2["version_num"] == 2
        arts = await eng.list_artifact_versions(cid, artifact_key="sales_chart")
        assert len(arts) == 2 and arts[0]["version_num"] == 2
        loaded = await eng.get_artifact_version(cid, "sales_chart")
        assert loaded is not None and "plt.bar" in loaded["recipe_code"]

        # 2. Verified-use idempotency & zero increment on dry-run preview
        it = await eng.upsert_memory_item(
            chat_id=cid, family="atomic", subject_user_id=11, speaker_user_id=11,
            statement="Участник 11 играет на электрогитаре Fender Stratocaster",
            associative_cues=["гитара", "fender", "stratocaster"],
            authority_tier=int(AuthorityTier.EXPLICIT_SELF_CONFIRMATION),
        )
        iid = int(it["id"])
        # Dry-run recall MUST NOT increment verified_use_count
        await eng.recall_system1(chat_id=cid, query="электрогитара Fender", dry_run=True)
        cur0 = await db.conn.execute("SELECT verified_use_count FROM memory_items WHERE id = ?", (iid,))
        assert int((await cur0.fetchone())["verified_use_count"]) == 0

        # Same turn_id credited twice -> increments strictly ONCE!
        assert await eng.record_verified_use(turn_id="turn_abc", item_version_id=iid) is True
        assert await eng.record_verified_use(turn_id="turn_abc", item_version_id=iid) is False
        cur1 = await db.conn.execute("SELECT verified_use_count FROM memory_items WHERE id = ?", (iid,))
        assert int((await cur1.fetchone())["verified_use_count"]) == 1
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_transparent_webp_ocr_and_prompt_budgets():
    # Budget guardrails
    schemas_chars = len(json.dumps(TOOL_SCHEMAS, ensure_ascii=False))
    assert schemas_chars < 31_500, f"TOOL_SCHEMAS grew to {schemas_chars} >= 31500"
    sys_prompt = build_static_system_prompt(
        persona=DEFAULT_PERSONAS[0],
        chat={"chat_id": -1001, "title": "Test", "chat_type": "group", "allow_stickers": 1, "allow_tg_links": 1},
        stickers=[],
    )
    assert len(sys_prompt) <= 18_500, f"static_sys grew to {len(sys_prompt)} > 18500"

    # Transparent RGBA WebP OCR compositing check (only when host tesseract is present)
    if shutil.which("tesseract"):
        im = Image.new("RGBA", (420, 140), (0, 0, 0, 0))
        draw = ImageDraw.Draw(im)
        font = None
        for cand in (
            "/usr/share/fonts/liberation-sans-fonts/LiberationSans-Bold.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/dejavu-sans-fonts/DejaVuSans-Bold.ttf",
        ):
            if Path(cand).is_file():
                font = ImageFont.truetype(cand, 44)
                break
        draw.text((24, 42), "HELLO TEST 2026", fill=(10, 10, 10, 255), font=font)
        buf = io.BytesIO()
        im.save(buf, format="WEBP")
        txt = await extract_ocr_text_local(buf.getvalue(), lang="eng")
        assert "HELLO" in txt.upper() or "TEST" in txt.upper() or "2026" in txt
