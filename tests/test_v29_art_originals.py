"""A new scene is drawn from the originals, so Slavik must see them in usable form after any number of follow-ups."""
from slavik_bot.db import Database
from slavik_bot.tool_domains.batch_helpers import ART_REF_RULE, format_art_originals

CID = -10077
CANON = "https://static.wikia.nocookie.net/umamusume/images/f/fd/Kitasan_Black_%28Main%29.png/revision/latest?cb=20210401"


async def _msg(db, mid, desc="", **kw):
    await db.save_message(chat_id=CID, msg_id=mid, sender_id=kw.get("sender", 5), sender_name=kw.get("name", "Аня"), sender_username="",
                          reply_to_msg_id=None, text="", media_type="photo", media_desc=desc)


async def test_follow_up_chain_leads_back_to_the_originals(tmp_path):
    db = Database(tmp_path / "a.db")
    await db.connect()
    try:
        own = [{"kind": "chat_msg", "msg_id": 100, "label": "Славик"}]
        await db.save_art_generation(chat_id=CID, msg_id=100, ref_notes="веб-реф: канон Китасан",
                                     refs=[{"kind": "web_url", "url": CANON}, {"kind": "avatar", "name": "Автор"}])
        await db.save_art_generation(chat_id=CID, msg_id=101, refs=own)
        # A loop must not hang, and an own picture without a saved order is not an original.
        await _msg(db, 90, "Сгенерированный арт: кот", sender=1, name="Славик")
        await _msg(db, 91, "Рисунок Ани")
        await db.save_art_generation(chat_id=CID, msg_id=102, refs=[
            {"kind": "chat_msg", "msg_id": 101}, {"kind": "chat_msg", "msg_id": 102}, {"kind": "chat_msg", "msg_id": 90}, {"kind": "chat_msg", "msg_id": 91}])
        gens = await db.attach_art_originals(CID, await db.list_recent_art_generations(CID, limit=3))
        text = format_art_originals(gens)
        assert CANON in text and 'participant_names=["Автор"]' in text and "канон Китасан" in text
        assert "ref_msg_ids=[91]" in text
        assert "#100, #101, #102" in text and "ref_msg_ids=[100" not in text and "[90" not in text
        assert [g["art"] for g in gens[-1]["originals"]] == [102, 100]
        await db.save_art_generation(chat_id=CID, msg_id=103, refs=[])
        assert format_art_originals(await db.attach_art_originals(CID, [await db.get_art_generation(CID, 103)])) == ""
    finally:
        await db.close()


def test_rule_keeps_edits_on_the_finished_picture():
    assert "оригиналы" in ART_REF_RULE and "edit_mode=true" in ART_REF_RULE
