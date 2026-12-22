"""Tests for v13.4.0 Knowledge Base 2.0:
- Hybrid semantic + FTS5 + lexical lore search (with strict chat isolation & similarity floors)
- Autonomous ChatDomainLearner (`study_chat_domain` full & refresh_live, `maybe_auto_onboard_chat`)
- Active Curiosity external learning (`run_chat_curiosity_pass` with citation verification)
- Web Panel Knowledge Base 2.0 API endpoints (`/api/v2/chats/{c}/knowledge*`)
- Shadow Benchmark `insider` suite registration.
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

_CATALOG = Path(__file__).resolve().parents[1] / "benchmarks" / "cases"  # private: real chat scenes

from slavik_bot.chat_learner import (
    maybe_auto_onboard_chat,
    run_chat_curiosity_pass,
    study_chat_domain,
)
from slavik_bot.db import Database
from slavik_bot.knowledge_base import (
    LIVE_STATUS_LORE_PREFIX,
    delete_lore_from_vector_index,
    search_lore_hybrid,
    sync_lore_vector_index,
    sync_stock_culture_lore,
)
from slavik_bot.memory_engine import AuthorityTier, MemoryEngine
from slavik_bot.panel.deps import PanelContext
from slavik_bot.panel.routers.world import build_router as build_world_router
from slavik_bot.shadow_bench.suite import load_benchmark_cases
from slavik_bot.vector_memory import EMBED_DIM, HybridVectorMemory


class _FakeEmbedLLM:
    """Deterministic fake LLM supporting both `embed_texts` (768d) and `chat_complete`."""

    def __init__(self, responses: list[str] | None = None, *, enable_embed: bool = True):
        self.settings = SimpleNamespace(
            opencode_go_api_key=("fake-key" if enable_embed else ""),
            tavily_api_key="",
        )
        self._responses = list(responses or [])
        self.calls: list[dict] = []

    @staticmethod
    def _semantic_vec(text: str) -> list[float]:
        # Map known semantic concepts into distinct orthogonal directions so paraphrased queries hit cleanly!
        low = (text or "").lower()
        v = np.zeros(EMBED_DIM, dtype=np.float32)
        if any(k in low for k in ("бразил", "pix", "пикс", "upi", "юпи", "расходник", "двести", "199", "биллинг")):
            v[0] = 1.0
            v[1] = 0.6
        if any(k in low for k in ("antigravity", "антигравити", "патчер", "jio", "джио", "t3code")):
            v[2] = 1.0
            v[3] = 0.5
        if any(k in low for k in ("iris", "ирис", "ссылк", "автокик", "бан за t.me")):
            v[4] = 1.0
        if any(k in low for k in ("базари", "нейромафи", "колобк", "инимег")):
            v[5] = 1.0
        if float(np.linalg.norm(v)) == 0.0:
            # Orthogonal noise direction for unrelated chitchat
            h = abs(hash(low[:40])) % 500 + 20
            v[h] = 1.0
        return (v / float(np.linalg.norm(v))).tolist()

    async def embed_texts(self, texts: list[str], dimensions: int = EMBED_DIM) -> list[list[float]]:
        return [self._semantic_vec(t)[:dimensions] for t in texts]

    async def chat_complete(self, messages, **kwargs):
        self.calls.append({"messages": messages, "kwargs": kwargs})
        content = self._responses.pop(0) if self._responses else "{}"
        return {"content": content, "usage": {"prompt_tokens": 120, "completion_tokens": 80}}


@pytest.mark.asyncio
async def test_hybrid_lore_search_semantic_paraphrase_isolation_and_delete(tmp_path):
    db = Database(str(tmp_path / "hybrid_lore.db"))
    await db.connect()
    llm = _FakeEmbedLLM()
    vec_mem = HybridVectorMemory(db, llm)
    try:
        await sync_stock_culture_lore(db)
        socrate_cid = -1004455207724
        other_cid = -1002453594458

        await db.upsert_lore(
            "chat_domain_socrate_test",
            "Каталог Socrate Store",
            "сократ, socrate",
            "В Socrate Store продают дешёвый расходник ChatGPT за 199 рублей, а бразильский биллинг тут не возят.",
            "",
            f"chat_{socrate_cid}",
        )
        n_idx = await sync_lore_vector_index(db, vec_mem, compute_embeddings=True)
        assert n_idx >= 10

        # 1. Paraphrased query WITHOUT exact acronym 'PIX' or 'UPI' hits BOTH Socrate catalog (#1!) and global billing lore!
        hits = await search_lore_hybrid(
            db,
            vec_mem,
            query="А тот бразильский способ оплаты за двести тут вообще есть?",
            focus_text="А тот бразильский способ оплаты за двести тут вообще есть?",
            chat_id=socrate_cid,
            limit=4,
            kind="community",
        )
        slugs = [h["slug"] for h in hits]
        assert slugs, "Expected semantic/FTS5 hits on paraphrased billing query"
        assert slugs[0] == "chat_domain_socrate_test"
        assert "tg_chatgpt_billing_methods" in slugs

        # 2. Strict chat isolation across ALL lanes (lexical + FTS5 + neural dense): Socrate catalog NEVER leaks to other_cid!
        hits_other = await search_lore_hybrid(
            db,
            vec_mem,
            query="А тот бразильский способ оплаты за двести тут вообще есть?",
            focus_text="А тот бразильский способ оплаты за двести тут вообще есть?",
            chat_id=other_cid,
            limit=5,
            kind="community",
        )
        other_slugs = [h["slug"] for h in hits_other]
        assert "chat_domain_socrate_test" not in other_slugs
        assert "tg_chatgpt_billing_methods" in other_slugs

        # 3. Casual unrelated chitchat returns [] (calibrated similarity floor prevents false hits!)
        hits_noise = await search_lore_hybrid(
            db,
            vec_mem,
            query="доброе утро всем как спалось",
            focus_text="доброе утро всем как спалось",
            chat_id=other_cid,
            limit=4,
            kind="community",
        )
        assert hits_noise == []

        # 4. Delete cleans vec_index too
        row_s = await db.get_lore("chat_domain_socrate_test")
        assert row_s is not None
        await db.delete_lore("chat_domain_socrate_test")
        await delete_lore_from_vector_index(db, row_id=int(row_s["id"]), slug="chat_domain_socrate_test")
        cur = await db.ro_conn.execute("SELECT COUNT(*) FROM vec_index WHERE kind='lore' AND ref_id=?", (int(row_s["id"]),))
        assert int((await cur.fetchone())[0]) == 0
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_study_chat_domain_full_and_refresh_live_with_erasure_fence(tmp_path):
    db = Database(str(tmp_path / "study.db"))
    await db.connect()
    me = MemoryEngine(db)
    await me.ensure_schema()
    cid = -1004455207724
    now = time.time()
    try:
        await db.upsert_chat(cid, title="Socrate Store | Чат")
        await db.update_chat(cid, enabled=1)
        await db.save_message(cid, 100, -1004313211853, "Socrate Store", "", None, "Пополнение ChatGPT Plus 1M (NW) 199₽ и GPAY 24ч 519₽", "", "", False, now - 100)
        await db.save_message(cid, 101, 42, "UserA", "usera", None, "UPI переживают первую ночь и живут норм", "", "", False, now - 80)
        # Erased user message before fence must NOT be fed to LLM!
        await db.save_message(cid, 102, 99, "ErasedUser", "erased", None, "СЕКРЕТНОЕ_УДАЛЕННОЕ_СЛОВО_999", "", "", False, now - 200)
        await db.conn.execute(
            "INSERT INTO memory_erasure_fences(chat_id, user_id, cutoff_ts, created_at) VALUES(?, ?, ?, ?)",
            (cid, 99, now - 50, now),
        )
        await db.conn.commit()

        full_json = json.dumps({
            "l3_passport": "Профиль чата Socrate Store: ТГ-шоп ИИ-подписок. Возят ChatGPT Plus NW (UPI 199₽) и GPAY 24ч (519₽), PIX не возят.",
            "domain_articles": [
                {
                    "topic": "Биллинг и гарантии Socrate",
                    "aliases": "upi, gpay, nw, 24ч",
                    "content": "UPI NW стоит 199₽ без гарантии, но если переживает первую ночь — живёт долго; GPAY с гарантией 24ч стоит 519₽.",
                    "src_msg_ids": [100, 101, 999999],  # 999999 is hallucinated and must be stripped!
                }
            ],
            "live_status": {
                "title": "Живые цены Socrate Store",
                "aliases": "цены, наличие, gpay, upi",
                "content": "Сейчас в стоке ChatGPT Plus NW по 199₽ и GPAY 24ч по 519₽.",
                "src_msg_ids": [100],
            },
        }, ensure_ascii=False)

        refresh_json = json.dumps({
            "live_status": {
                "title": "Живые цены Socrate Store",
                "aliases": "цены, наличие, gpay",
                "content": "GPAY 24ч обновился до 549₽, UPI NW всё ещё 199₽.",
                "src_msg_ids": [100],
            },
            "new_domain_article": None,
        }, ensure_ascii=False)

        llm = _FakeEmbedLLM([full_json, refresh_json])
        vec_mem = HybridVectorMemory(db, llm)

        res_full = await study_chat_domain(
            db, me, llm, cid, mode="full", vec_mem=vec_mem, fetch_telegraph=False
        )
        assert res_full["ok"] is True
        assert res_full["applied"]["passport"] == "created"
        assert res_full["applied"]["articles_saved"] == 1
        assert res_full["applied"]["live_status"] == "created"

        # Erasure fence respected: erased message never leaked into study prompt!
        prompt_sent = llm.calls[0]["messages"][1]["content"]
        assert "СЕКРЕТНОЕ_УДАЛЕННОЕ_СЛОВО_999" not in prompt_sent

        # Verify hallucinated msg_id 999999 was stripped, valid #100/#101 kept, and live_status has date stamp!
        chat_rows = [r for r in await db.list_lore_for_chat(cid) if r["scope"] == f"chat_{cid}"]
        by_slug = {r["slug"]: r for r in chat_rows}
        live_slug = f"{LIVE_STATUS_LORE_PREFIX}{abs(cid)}"
        assert live_slug in by_slug
        assert "[Актуально на " in by_slug[live_slug]["content"]
        dom_row = next(r for sl, r in by_slug.items() if sl.startswith("chat_domain_"))
        assert "999999" not in dom_row["content"]
        assert "#100" in dom_row["content"]

        # Verify L3 snapshot now contains the new domain passport!
        cur_sn = await db.ro_conn.execute("SELECT world_text FROM memory_snapshots WHERE chat_id=?", (cid,))
        wt = str((await cur_sn.fetchone())["world_text"] or "")
        assert "Профиль чата Socrate Store" in wt

        # `maybe_auto_onboard_chat` must skip because passport already exists!
        bot_stub = SimpleNamespace(db=db, memory_engine=me, llm=llm, client=None, vec_mem=vec_mem)
        ob_res = await maybe_auto_onboard_chat(bot_stub, cid, delay_sec=0.0)
        assert ob_res.get("skipped") == "already_has_passport"

        # `refresh_live` updates live_status board without touching existing L3 passport!
        res_ref = await study_chat_domain(
            db, me, llm, cid, mode="refresh_live", vec_mem=vec_mem, fetch_telegraph=False
        )
        assert res_ref["ok"] is True
        assert res_ref["applied"]["passport"] == "skipped"
        assert res_ref["applied"]["live_status"] == "updated"
        live_after = await db.get_lore(live_slug)
        assert live_after is not None and "549₽" in live_after["content"]
    finally:
        await db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("universal", [None, True, "false"])
async def test_active_curiosity_learns_external_term_with_honest_provenance(tmp_path, universal):
    db = Database(str(tmp_path / "curiosity.db"))
    await db.connect()
    me = MemoryEngine(db)
    await me.ensure_schema()
    cid = -1002091083757
    now = time.time()
    try:
        await db.upsert_chat(cid, title="ForgetMe | Comms")
        await db.update_chat(cid, enabled=1)
        for i, txt in enumerate([
            "Кто пробовал новый компилятор Zig 0.15 под локальный инференс?",
            "Да, в Zig 0.15 вроде новый async I/O и сборка быстрее",
            "А у кого на Zig 0.15 собрался llama.cpp без костылей?",
            "Я вчера тестил Zig 0.15 на Mac, полет нормальный",
            "Надо будет глянуть релиз ноуты по Zig 0.15 вечерком",
            "Скиньте потом бенчмарки по сборке, интересно сравнить",
        ], 1):
            await db.save_message(cid, 500 + i, 10 + i, f"Dev{i}", "", None, txt, "", "", False, now - 600 + i * 10)

        pick_json = json.dumps({
            "candidates": [
                {
                    "topic": "Zig 0.15",
                    "search_query": "Zig 0.15 release features async IO",
                    "aliases": "zig, zig 0.15",
                    "src_msg_ids": [501, 502],
                },
                {
                    "topic": "Фейк с выдуманным id",
                    "search_query": "fake term",
                    "aliases": "fake",
                    "src_msg_ids": [999999],
                },
            ]
        }, ensure_ascii=False)
        distill_json = json.dumps({
            **({"is_universal_knowledge": universal} if universal is not None else {}),
            "worth_saving": True,
            "topic": "Zig 0.15",
            "aliases": "zig, zig 0.15, компилятор zig",
            "content": "Zig 0.15 — релиз системного языка программирования с обновлённым I/O-интерфейсом и ускоренной инкрементальной сборкой.",
        }, ensure_ascii=False)

        # Other helpers also run between pick and distillation. Bind fixtures by session.
        class CuriosityLLM(_FakeEmbedLLM):
            async def chat_complete(self, messages, **kw):
                key = kw.get("session_key")
                return {"content": {f"curiosity_pick_{cid}": pick_json,
                                    f"curiosity_distill_{cid}": distill_json}.get(key, "{}")}

        llm = CuriosityLLM()
        vec_mem = HybridVectorMemory(db, llm)

        async def _fake_web(q: str):
            return [{"title": "Zig 0.15 Release Notes", "url": "https://ziglang.org", "snippet": "Zig 0.15 introduces new I/O and faster builds."}]

        res = await run_chat_curiosity_pass(
            db, me, llm, cid, vec_mem=vec_mem, max_queries=2, web_search_fn=_fake_web
        )
        assert res["ok"] is True
        assert res["candidates"] == 1  # hallucinated 999999 dropped!
        assert len(res["learned"]) == 1
        slug = res["learned"][0]["slug"]
        row = await db.get_lore(slug)
        assert row is not None
        if universal is True:
            assert row["scope"] == "global" and "#501" not in row["content"]
        else:
            assert row["scope"] == f"chat_{cid}"
            assert "изучено извне" in row["content"] and "#501" in row["content"]
    finally:
        await db.close()


def test_panel_knowledge_endpoints_and_insider_shadow_suite(tmp_path):
    # 1. Verify Shadow Bench 'insider' suite loads all 6 cases cleanly
    if _CATALOG.is_dir():
        insider_cases = load_benchmark_cases(suite="insider")
        assert len(insider_cases) == 6
        cids = {c["case_id"] for c in insider_cases}
        assert "kb_k01_socrate_37378_upi_pix" in cids
        assert "kb_k02_socrate_semantic_paraphrase" in cids
        assert "kb_k06_cross_chat_privacy_isolation" in cids

    # 2. Verify FastAPI Knowledge Base 2.0 Panel endpoints end-to-end
    import asyncio
    db = Database(str(tmp_path / "panel_kb.db"))
    asyncio.run(db.connect())
    me = MemoryEngine(db)
    asyncio.run(me.ensure_schema())
    llm = _FakeEmbedLLM(enable_embed=False)
    vec_mem = HybridVectorMemory(db, llm)
    bot_stub = SimpleNamespace(client=None, vec_mem=vec_mem, memory_engine=me)
    pctx = PanelContext(
        settings=SimpleNamespace(owner_id=1529155574, tavily_api_key=""),
        db=db,
        llm=llm,
        bot=bot_stub,
        memory_engine=me,
    )
    app = FastAPI()
    app.include_router(build_world_router(pctx), prefix="/api/v2")
    client = TestClient(app)

    cid = -1004455207724
    # Save passport
    r_p = client.post(
        f"/api/v2/chats/{cid}/knowledge/passport",
        json={"statement": "Профиль чата Socrate Store: ТГ-шоп ИИ-подписок (UPI NW, GPAY 24ч, CDK)."},
    )
    assert r_p.status_code == 200 and r_p.json()["ok"] is True

    # Save chat-local lore
    r_l = client.post(
        f"/api/v2/chats/{cid}/knowledge/lore",
        json={"title": "Тест-каталог", "aliases": "nw, upi", "content": "Тестовая инсайдерская карточка чата.", "scope": "chat"},
    )
    assert r_l.status_code == 200 and r_l.json()["ok"] is True
    saved_slug = r_l.json()["slug"]

    # Fetch full KB cockpit state
    r_g = client.get(f"/api/v2/chats/{cid}/knowledge")
    assert r_g.status_code == 200
    body = r_g.json()
    assert body["passport"] is not None
    assert "Socrate Store" in body["passport"]["statement"]
    assert any(x["slug"] == saved_slug for x in body["chat_curated_lore"])

    # Delete lore
    r_d = client.delete(f"/api/v2/chats/{cid}/knowledge/lore/{saved_slug}")
    assert r_d.status_code == 200 and r_d.json()["ok"] is True
    asyncio.run(db.close())
