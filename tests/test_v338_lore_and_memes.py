"""v33.8: the chat's lore reaches the answer, and a photo's caption is not taken for a meme's name.

22.12.2026: a 1.2 s limit dropped the lore in 77 turns of 99, and a manga page Max had posted with «Давай, Славик»
(a request to translate it) was sent under Embro's news as a cheering meme."""

import asyncio

import pytest

from slavik_bot import knowledge_base
from slavik_bot.db import Database
from slavik_bot.persona import _vault_line, vault_title, without_bot_name
from slavik_bot.style_coach import build_style_coach_context

CID = -100338


@pytest.fixture
async def db(tmp_path):
    d = Database(tmp_path / "t.db")
    await d.connect()
    yield d
    await d.close()


@pytest.mark.asyncio
async def test_late_lore_is_answered_by_the_local_search(db, monkeypatch):
    await db.upsert_lore("rudolf", "Картонный Рудольф", "рудольф", "Картонный Рудольф поручитель на каждом банкете", "", f"chat_{CID}")

    async def slow(*a, **k):
        await asyncio.sleep(5)

    monkeypatch.setattr(knowledge_base, "search_lore_hybrid", slow)
    rows, source = await knowledge_base.search_lore_in_time(
        db, None, budget_sec=0.05, query="где рудольф", focus_text="где рудольф", chat_id=CID, limit=5, kind="community", use_remote_embed=True)
    assert source == "local:timeout" and [r["slug"] for r in rows] == ["rudolf"]


@pytest.mark.asyncio
async def test_lore_in_time_comes_from_the_full_search(db):
    await db.upsert_lore("rudolf", "Картонный Рудольф", "рудольф", "Картонный Рудольф поручитель на каждом банкете", "", f"chat_{CID}")
    rows, source = await knowledge_base.search_lore_in_time(
        db, None, query="где рудольф", focus_text="где рудольф", chat_id=CID, limit=5, kind="community", use_remote_embed=False)
    assert source == "ok" and [r["slug"] for r in rows] == ["rudolf"]


@pytest.mark.asyncio
async def test_a_photo_is_not_found_by_slaviks_name_and_shows_its_caption_as_a_caption(db):
    mid = await db.save_media_item(CID, 1, "photo", "Давай, Славик", "фото, Макс", "Давай, Славик",
                                   "Манга-комикс в четырёх панелях: девушка с лошадиными ушками и мужчина в жилете", "/tmp/x.jpg", "image/jpeg",
                                   source_kind="auto_photo", sender_name="Макс")
    query = without_bot_name("Славик, решил завести бусти")
    assert query == "решил завести бусти" and without_bot_name("слава славному Славику!") == "слава славному"
    assert await db.search_media_vault(query, limit=8, chat_id=CID) == []
    found = await db.search_media_vault("манга", limit=8, chat_id=CID)
    assert [r["id"] for r in found] == [mid]
    assert "прислано с подписью «Давай, Славик»" in _vault_line(found[0], desc_limit=220)
    assert vault_title({"title": "Кот за рулём", "note": "", "source_kind": "manual"}) == "Кот за рулём"
    seen = build_style_coach_context(meme_hits=found)
    assert "прислано с подписью" in seen and "на картинке: Манга-комикс" in seen
