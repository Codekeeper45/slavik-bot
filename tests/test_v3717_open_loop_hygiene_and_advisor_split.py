from __future__ import annotations

from types import SimpleNamespace

import pytest

from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.memory import MemoryManager
from slavik_bot.memory_engine import AuthorityTier, MemoryEngine
from slavik_bot.style_coach import (
    _build_advisor_candidate_chain,
    _style_coach_fallback_chain,
)


@pytest.mark.asyncio
async def test_open_loop_model_merge_and_resolve(tmp_path):
    db = Database(tmp_path / "ol_dedup.db")
    await db.connect()
    mem = MemoryEngine(db)
    await mem.ensure_schema()
    try:
        cid = -1001953788663
        uid = 1529155574
        await db.upsert_chat(cid, title="Мафия", chat_type="group")
        await db.update_chat(cid, enabled=1)

        r1 = await mem.upsert_memory_item(
            chat_id=cid, family="atomic", kind="open_loop",
            subject_user_id=uid, speaker_user_id=uid,
            statement="Embro попросил оформить код калькулятора в PDF, Word и PPTX со скриншотами интерфейса",
            authority_tier=int(AuthorityTier.INFERRED_OR_JOKE), share_scope="local",
        )
        assert r1["ok"] and not r1.get("deduped")

        # v39: only an evidence-backed model decision can merge a paraphrase.
        r2 = await mem.upsert_memory_item(
            chat_id=cid, family="atomic", kind="open_loop",
            subject_user_id=0, speaker_user_id=uid,
            statement="Собрать PDF, Word и PPTX с кодом калькулятора и скриншотами интерфейса",
            authority_tier=int(AuthorityTier.INFERRED_OR_JOKE), share_scope="local",
        )
        assert r2["ok"] and r2["id"] != r1["id"]
        await db.save_message(cid, 12, uid, "Embro", "", None, "Да, речь об одном заказе")
        merged = await mem.apply_story_mutation(
            chat_id=cid, action="merge", target_ids=[r1["id"], r2["id"]],
            expected_versions=[1, 1], evidence_msg_ids=[12], statement="Оформить калькулятор в PDF, Word и PPTX",
        )
        assert merged["merged_ids"] == [r2["id"]]

        # Unrelated open_loop is still inserted separately
        r3 = await mem.upsert_memory_item(
            chat_id=cid, family="atomic", kind="open_loop",
            subject_user_id=uid, speaker_user_id=uid,
            statement="Скинуть рецепт борща вечером",
            authority_tier=int(AuthorityTier.INFERRED_OR_JOKE), share_scope="local",
        )
        assert r3["ok"] and not r3.get("deduped")
        assert r3["id"] != r1["id"]

        # S2 parser extracts resolve_open_loops cleanly
        parsed_ids = MemoryManager._parse_resolved_open_loops(
            '```json\n{"summary": "Ок", "palace": [], "resolve_open_loops": [' + str(merged["id"]) + ']}\n```'
        )
        assert parsed_ids == [merged["id"]]

        res = await mem.change_item(
            item_id=merged["id"], op="resolve_loop", actor_user_id=0,
            authority_tier=int(AuthorityTier.PEER_ASSERTION), reason="done", expected_chat_id=cid,
        )
        assert res["ok"] is True
        cur = await db.ro_conn.execute(
            "SELECT COUNT(*) FROM memory_items WHERE scope_chat_id=? AND kind='open_loop' AND status='active'",
            (cid,),
        )
        assert (await cur.fetchone())[0] == 1
    finally:
        await db.close()


def test_style_coach_and_advisor_chains_exclude_broken_custom_glm53():
    llm = SimpleNamespace(
        settings=Settings(
            telegram_api_id=1, telegram_api_hash="h",
            opencode_go_api_key="oc", cliproxy_api_key="cp",
            custom_llm_base_url="https://ikhdev.test/v1", custom_llm_api_key="ik",
        ),
        custom_base_url="https://ikhdev.test/v1",
        custom_api_key="ik",
        custom_models=["gemini-4-helium", "deepseek-v4.1-flash-1017", "glm-5.3-flash", "glm-5.3", "qwen4-max"],
        is_opencode_go_cooled=lambda: True,
    )

    ch_hel = _style_coach_fallback_chain("custom/gemini-4-helium", llm)
    assert "custom/glm-5.3" not in ch_hel
    assert ch_hel[0] == "custom/deepseek-v4.1-flash-1017"

    ch_glm = _style_coach_fallback_chain("custom/glm-5.3-flash", llm)
    assert "custom/glm-5.3" not in ch_glm
    assert ch_glm[0] == "custom/deepseek-v4.1-flash-1017"

    adv_int = _build_advisor_candidate_chain(
        llm, mode="intent", primary_model="custom/gemini-4-helium", fallback_model="custom/glm-5.3-flash"
    )
    assert "custom/glm-5.3" not in adv_int
    assert adv_int[0] == "custom/gemini-4-helium"
    assert adv_int[1] == "custom/deepseek-v4.1-flash-1017"
