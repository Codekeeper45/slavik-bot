"""Regression tests for v34.3.5: native vec_semantic recall, guillemet-free compact director tail, and robust used_in_reply crediting."""
from __future__ import annotations

from types import SimpleNamespace
import numpy as np
import pytest

from slavik_bot.db import Database
from slavik_bot.memory_engine.afterthought import _credit_replies, _parse_ref_int
from slavik_bot.memory_engine.engine import MemoryEngine
from slavik_bot.vector_memory import EMBED_DIM
from slavik_bot import style_coach as sc


def test_compact_director_tail_and_rhythm_have_no_guillemets():
    tail = sc.format_style_coach_tail_block("Короткий дерзкий угол.")
    assert "«" not in sc.FACT_FOCUS and "»" not in sc.FACT_FOCUS
    assert "«" not in sc.CHAT_RHYTHM and "»" not in sc.CHAT_RHYTHM
    assert "«" not in tail and "»" not in tail
    assert "прямо из роли" in tail
    assert sc.CHAT_RHYTHM in tail
    assert sc.FACT_FOCUS in tail
    assert "### Совет по подаче" in tail


@pytest.mark.asyncio
async def test_credit_replies_parses_prefixed_ids_and_punctuated_quotes():
    recorded: list[tuple[str, int, str]] = []

    class FakeEngine:
        async def record_verified_use(self, *, turn_id: str, item_version_id: int, use_kind: str) -> bool:
            recorded.append((turn_id, item_version_id, use_kind))
            return True

    assert _parse_ref_int("M-15195") == 15195
    assert _parse_ref_int("#43895") == 43895
    assert _parse_ref_int(42) == 42
    assert _parse_ref_int(True) == 0

    evidence = {
        (43895, 15195): (
            "turn-abc",
            "Помню, ты делал бота с локальной Qwen и хотел бесплатный ключ.",
            "Помню, ты делал бота с локальной Qwen и хотел бесплатный ключ.",
        )
    }
    parsed = {
        "used_in_reply": [
            {"reply_id": "#43895", "memory_id": "M-15195", "quote": "«делал бота с локальной Qwen»"},
            {"reply_id": "43895", "memory_id": "15195", "quote": "корот"},  # <6 chars -> rejected
            {"reply_id": "43895", "memory_id": "15195", "quote": "выдуманный текст которого нет"},  # not in reply -> rejected
        ]
    }
    credited = await _credit_replies(FakeEngine(), parsed, evidence)
    assert credited == 1
    assert recorded == [("turn-abc", 15195, "used_in_reply")]


@pytest.mark.asyncio
async def test_recall_system1_supplements_local_vec_semantic(tmp_path):
    db = Database(tmp_path / "vec_sem.db")
    await db.connect()
    try:
        await db.upsert_chat(-901, "LocalChat", "local")
        await db.upsert_chat(-902, "OtherChat", "other")

        q_vec = np.zeros(EMBED_DIM, dtype=np.float32)
        q_vec[0] = 1.0

        class FakeVecMem:
            llm = None
            _query_embed_cache = {}
            async def _get_query_vector(self, q: str):
                return q_vec

        engine = MemoryEngine(db, vec_mem=FakeVecMem())
        await engine.ensure_schema()

        # Insert a local memory with no lexical overlap to the query ("кофейный напиток")
        res_local = await engine.upsert_memory_item(
            chat_id=-901,
            statement="Вася обожает капучино на овсяном молоке по утрам",
            family="atomic",
            kind="preference",
            subject_user_id=99,
            speaker_user_id=99,
            source_msg_id=100,
        )
        local_id = int(res_local["id"])
        # Insert a memory in another chat (must NOT leak!)
        res_other = await engine.upsert_memory_item(
            chat_id=-902,
            statement="Петя пьёт только эспрессо без сахара",
            family="atomic",
            kind="preference",
            subject_user_id=20,
            speaker_user_id=20,
            source_msg_id=101,
        )
        other_id = int(res_other["id"])

        v_match = np.zeros(EMBED_DIM, dtype=np.float16)
        v_match[0] = np.float16(1.0)
        await db.conn.execute(
            "INSERT OR REPLACE INTO vec_index (chat_id, thread_id, kind, ref_id, ts, author, text, dim, vec) VALUES (?,0,'memory_item',?,1,'u','t',?,?)",
            (-901, local_id, EMBED_DIM, v_match.tobytes()),
        )
        await db.conn.execute(
            "INSERT OR REPLACE INTO vec_index (chat_id, thread_id, kind, ref_id, ts, author, text, dim, vec) VALUES (?,0,'memory_item',?,1,'u','t',?,?)",
            (-902, other_id, EMBED_DIM, v_match.tobytes()),
        )
        await db.conn.commit()

        s1 = await engine.recall_system1(chat_id=-901, query="подскажи про любимый бодрящий напиток", sender_id=10, dry_run=True)
        assert f"M-{local_id}" in s1.shown_refs
        assert f"M-{other_id}" not in s1.shown_refs
        assert "капучино на овсяном молоке" in s1.rendered_dynamic_block
        assert local_id in s1.trace.get("vec_semantic_ids", [])
    finally:
        await db.close()
