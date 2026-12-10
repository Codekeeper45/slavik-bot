"""Tests for v13.3.0 Curated Telegram Knowledge Base, 2-char acronym lore recall,
L3 domain passports, and ongoing chat-domain auto-learning."""
from __future__ import annotations

import asyncio
import pytest

from slavik_bot.db import Database
from slavik_bot.knowledge_base import (
    TELEGRAM_CULTURE_LORE,
    sync_stock_culture_lore,
    upsert_learned_domain_lore,
)
from slavik_bot.memory import MemoryManager
from slavik_bot.memory_engine import AuthorityTier, MemoryEngine
from slavik_bot.memory_engine.dream import verify_dream_output
from slavik_bot.persona import DEFAULT_PERSONAS, build_static_system_prompt
from slavik_bot.style_coach import build_style_coach_context


@pytest.mark.asyncio
async def test_stock_culture_lore_sync_and_manual_edit_preservation(tmp_path):
    db = Database(str(tmp_path / "kb.db"))
    await db.connect()
    try:
        synced = await sync_stock_culture_lore(db)
        assert synced == len(TELEGRAM_CULTURE_LORE)
        # Second call is a no-op
        assert await sync_stock_culture_lore(db) == 0

        # Manual edit to a stock item must NOT be clobbered if hash changes
        orig = await db.get_lore("tg_ai_shop_abbreviations")
        assert orig is not None
        await db.upsert_lore(
            "tg_ai_shop_abbreviations",
            orig["title"],
            orig["aliases"],
            orig["content"] + " [manual edit]",
            "",
            "global",
        )
        await db.set_setting("tg_culture_lore_hash", "force_resync")
        await sync_stock_culture_lore(db)
        after = await db.get_lore("tg_ai_shop_abbreviations")
        assert after is not None and "[manual edit]" in after["content"]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_search_lore_two_char_acronyms_stopwords_and_chat_isolation(tmp_path):
    db = Database(str(tmp_path / "lore.db"))
    await db.connect()
    try:
        await sync_stock_culture_lore(db)
        # Add chat-specific Socrate Store catalog lore
        await db.upsert_lore(
            "chat_domain_socrate_catalog",
            "Ассортимент Socrate Store",
            "socrate, сократ, upi, gpay, nw, cdk, claude, 6-7d",
            "Socrate Store продаёт ChatGPT Plus 1M NW (UPI ~199₽) и GPAY 24ч (~519₽), но не PIX.",
            "",
            "chat_-1004455207724",
        )

        # 2-char acronym 'NW' matches both local and global lore in Socrate Store, with chat-local #1!
        hits_nw = await db.search_lore("купил 2 ака гпт nw", limit=5, chat_id=-1004455207724, kind="community", focus_text="купил 2 ака гпт nw")
        slugs_nw = [h["slug"] for h in hits_nw]
        assert slugs_nw[0] == "chat_domain_socrate_catalog"
        assert "tg_ai_shop_abbreviations" in slugs_nw

        # Strict chat isolation: Socrate Store catalog MUST NEVER appear in another chat!
        hits_other = await db.search_lore("upi pix nw chatgpt", limit=5, chat_id=-1009999999999, kind="community", focus_text="upi pix nw chatgpt")
        slugs_other = [h["slug"] for h in hits_other]
        assert "chat_domain_socrate_catalog" not in slugs_other
        assert "tg_chatgpt_billing_methods" in slugs_other

        # Trivial 2-char stopwords ('на по из ок') must NOT trigger spurious hits
        hits_stop = await db.search_lore("ок ну да на по из то", limit=5, chat_id=-1009999999999, kind="community")
        assert hits_stop == []
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_upsert_learned_domain_lore_dedup_provenance_and_cap(tmp_path):
    db = Database(str(tmp_path / "dom.db"))
    await db.connect()
    try:
        cid = -1004455207724
        # Curated manual entry should never be evicted by auto-cap
        await db.upsert_lore("chat_domain_curated", "Паспорт чата", "сократ", "Кураторский паспорт.", "", f"chat_{cid}")

        r1 = await upsert_learned_domain_lore(
            db,
            chat_id=cid,
            topic="Gemini CDK 3m",
            content="Ключ активации Gemini Pro на 3 месяца (~259₽), повторный ключ на тот же аккаунт не встаёт.",
            aliases="cdk, gemini, 3m",
            src_msg_ids=[37036, 37227],
            source_tag="compress",
            max_auto_per_chat=3,
        )
        assert r1["ok"] is True
        assert r1["scope"] == f"chat_{cid}"
        assert r1["updated"] is False

        # Same topic updates in place instead of duplicating, and merges aliases
        r2 = await upsert_learned_domain_lore(
            db,
            chat_id=cid,
            topic="Gemini CDK 3m",
            content="Ключ активации Gemini Pro на 3 месяца (~259₽), активация через gemini.socrate.store.",
            aliases="активатор, redeemkey",
            src_msg_ids=[37108],
            source_tag="dream",
            max_auto_per_chat=3,
        )
        assert r2["ok"] is True
        assert r2["slug"] == r1["slug"]
        assert r2["updated"] is True
        row = await db.get_lore(r1["slug"])
        assert row is not None
        assert "#37108" in row["content"]
        assert "cdk" in row["aliases"] and "redeemkey" in row["aliases"]

        # Cap enforcement trims oldest auto entries only, preserving curated `chat_domain_*`
        for idx in range(4):
            await upsert_learned_domain_lore(
                db,
                chat_id=cid,
                topic=f"Авто-термин {idx}",
                content=f"Описание нового термина чата номер {idx} для проверки лимита.",
                aliases=f"term{idx}",
                src_msg_ids=[1000 + idx],
                max_auto_per_chat=3,
            )
        rows = await db.list_lore_for_chat(cid)
        slugs = {r["slug"] for r in rows}
        assert "chat_domain_curated" in slugs
        auto_rows = [r for r in rows if str(r["slug"]).startswith("domain_")]
        assert len(auto_rows) <= 3
    finally:
        await db.close()


def test_compress_parser_and_dream_verifier_support_domain_lore():
    raw_compress = (
        '{"summary": "Обсудили UPI и GPAY.", "palace": ['
        '{"hall": "domain", "topic": "UPI vs GPAY", "quote": "В шопе возят UPI NW по 199₽ и GPAY 24ч по 519₽.", '
        '"keywords": "upi, gpay, nw", "salience": 8, "src": [37180, 37232]}]}'
    )
    summ, palace = MemoryManager._parse_compress_response(raw_compress)
    assert summ == "Обсудили UPI и GPAY."
    assert len(palace) == 1
    assert palace[0]["hall"] == "domain"
    assert palace[0]["topic"] == "UPI vs GPAY"

    verified, stats = verify_dream_output(
        {
            "domain_lore": [
                {
                    "topic": "Патчер Antigravity",
                    "aliases": "antigravity, патчер, t3code",
                    "content": "Для входа в Antigravity с РФ-акка юзают патчер (есть риск бана) или t3code как безопасный компромисс.",
                    "src": [224484],
                },
                {
                    "topic": "Фейк без источника",
                    "aliases": "фейк",
                    "content": "Выдуманный факт с несуществующим msg_id.",
                    "src": [999999],
                },
            ]
        },
        msg_rows_by_id={224484: {"msg_id": 224484, "sender_id": 10, "is_bot": 0, "ts": 1000.0}},
        active_items_by_id={},
    )
    assert len(verified["domain_lore"]) == 1
    assert verified["domain_lore"][0]["topic"] == "Патчер Antigravity"
    assert stats["kept"] == 1 and stats["dropped"] == 1


@pytest.mark.asyncio
async def test_l3_domain_card_sorts_first_and_preserves_full_length(tmp_path):
    db = Database(str(tmp_path / "l3.db"))
    await db.connect()
    me = MemoryEngine(db)
    await me.ensure_schema()
    try:
        cid = -1004455207724
        await me.upsert_memory_item(
            chat_id=cid,
            family="culture",
            kind="meme",
            statement="Обычный локальный мем чата про помидоры маслом.",
            authority_tier=int(AuthorityTier.INFERRED_OR_JOKE),
            salience=7,
        )
        long_domain = (
            "Профиль чата Socrate Store: ТГ-магазин ИИ-подписок (@SocrateStore_adm, gemini.socrate.store). "
            "Возят ChatGPT Plus NW (UPI ~199₽), GPAY 24ч (~519₽), Business Admin 4 слота (W12H), "
            "Gemini CDK 3m (~259₽), Claude Pro 6-7D NW и CDK 1M. PIX не возят; все знают ACC/CDK/NW/FW."
        )
        await me.upsert_memory_item(
            chat_id=cid,
            family="culture",
            kind="domain",
            statement=long_domain,
            authority_tier=int(AuthorityTier.ADMIN_POLICY),
            pinned=True,
            salience=9,
            share_scope="local",
        )
        snap = await me.publish_world_snapshot(cid, force=True)
        assert snap.get("ok") is True
        cur_sn = await db.conn.execute("SELECT world_text FROM memory_snapshots WHERE chat_id = ?", (cid,))
        row_sn = await cur_sn.fetchone()
        wt = str(row_sn["world_text"] or "") if row_sn else ""
        assert "Профиль чата Socrate Store" in wt
        assert "PIX не возят" in wt  # >180 chars preserved up to 280 chars for kind='domain'!
        # Domain card appears BEFORE ordinary meme
        assert wt.index("Профиль чата Socrate Store") < wt.index("помидоры маслом")
    finally:
        await db.close()


def test_style_coach_context_and_static_prompt_budget():
    ctx = build_style_coach_context(
        chat_domain_brief="Культура чата: Socrate Store — магазин ИИ-подписок (UPI NW, GPAY 24ч, CDK).",
        matched_lore=[{"title": "UPI vs PIX", "content": "UPI и PIX — дешёвые расходники; в Socrate возят UPI и GPAY."}],
    )
    assert "ПРОФИЛЬ И СПЕЦИФИКА ЭТОГО ЧАТА" in ctx
    assert "Socrate Store" in ctx
    assert "UPI vs PIX" in ctx

    p = next(x for x in DEFAULT_PERSONAS if x["id"] == "slavik")
    st = [{"doc_id": i, "alt_emoji": "😀", "pack_short": f"p{i}", "description": f"desc {i}"} for i in range(12)]
    sfw = build_static_system_prompt(p, {"allow_stickers": 1, "allow_nsfw": 0}, st)
    nsfw = build_static_system_prompt(p, {"allow_stickers": 1, "allow_nsfw": 1}, st)
    assert len(sfw) <= 18500
    assert len(nsfw) <= 18500
    assert "лекциями по ToS" in sfw
