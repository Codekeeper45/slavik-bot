"""Review 06.12 (audit of memory and recent actions) + batch pictures.

- Several arts per turn and the turn's found web images go out as ONE album; every album item is stored with
  «часть альбома из N шт., это k-я», so a reply to one picture tells Slavik it belongs to a set (#26880 «на русском»).
- Web albums: stills re-encoded to JPEG, gifs sent on their own («media object is invalid», #26829/#26833).
- Art participants are auto-detected only in the human's request (Slavik's «чашки кофе» pulled in «Злой Кофе»).
- A quiet forum topic borrows the whole chat: other-topic rows are marked (#26842 «уже накидал выше»).
- Compressed memory items keep their real source message and authors instead of the chunk end.
- Moving own messages to another topic, stories are unwrapped before download.
"""
from __future__ import annotations

import asyncio
import io
from types import SimpleNamespace

from PIL import Image

from slavik_bot import album_batch
from slavik_bot.album_batch import TurnAlbum
from slavik_bot.media_utils import album_photo_bytes, unwrap_story_media
from slavik_bot.memory import MemoryManager, _compress_item_provenance, format_history_lines, mark_other_topic_rows
from slavik_bot.prompt_assembler import assemble_chat_messages


def _png(color=(10, 20, 30), size=(64, 48), mode="RGB") -> bytes:
    b = io.BytesIO()
    Image.new(mode, size, color if mode == "RGB" else color + (120,)).save(b, "PNG")
    return b.getvalue()


class _Sender:
    def __init__(self):
        self.albums: list[dict] = []
        self.singles: list[dict] = []
        self.next_id = 500

    async def send_album_safe(self, client, chat_id, files, *, captions=None, **kw):
        ids = list(range(self.next_id, self.next_id + len(files)))
        self.next_id += len(files)
        self.albums.append({"n": len(files), "captions": list(captions or []), "ids": ids,
                            "formats": [Image.open(io.BytesIO(f.getvalue())).format for f in files]})
        return ids

    async def send_file_safe(self, client, chat_id, bio, *, caption=None, **kw):
        self.next_id += 1
        self.singles.append({"caption": caption, "id": self.next_id})
        return self.next_id


async def test_two_arts_and_a_found_image_leave_as_one_album_in_call_order():
    snd = _Sender()
    alb = TurnAlbum(sender=snd, client=None, chat_id=-1, reply_to=7)
    a1 = alb.reserve("art", "перевод 1")
    a2 = alb.reserve("art", "перевод 2")
    recorded: list[tuple[int, str]] = []

    async def _rec(mid, note):
        recorded.append((mid, note))

    alb.add_ready("web", "url", _png(), name="w.jpg", caption="найдено", on_sent=_rec)
    await alb.seal()
    assert snd.albums == [], "nothing leaves while arts are still drawing"
    r1, r2 = await asyncio.gather(
        alb.fulfil(a1, _png((200, 0, 0), mode="RGBA"), name="a1.png", caption="рефы 1"),
        alb.fulfil(a2, _png((0, 200, 0)), name="a2.png", caption="рефы 2"),
    )
    assert len(snd.albums) == 1 and snd.albums[0]["n"] == 3 and not snd.singles
    assert snd.albums[0]["captions"] == ["рефы 1", "рефы 2", "найдено"]
    assert set(snd.albums[0]["formats"]) == {"JPEG"}
    assert r1 == (500, "часть альбома из 3 шт. (#500–#502), это 1-я")
    assert r2[0] == 501 and recorded == [(502, "часть альбома из 3 шт. (#500–#502), это 3-я")]


async def test_failed_art_drops_out_and_single_survivor_goes_as_plain_photo():
    snd = _Sender()
    alb = TurnAlbum(sender=snd, client=None, chat_id=-1, reply_to=7)
    a1, a2 = alb.reserve("art", "x"), alb.reserve("art", "y")
    await alb.seal()
    await alb.withdraw(a2)
    mid, note = await alb.fulfil(a1, _png(), name="a.png", caption="")
    assert snd.albums == [] and len(snd.singles) == 1 and mid == snd.singles[0]["id"] and note == ""


async def test_straggler_does_not_hold_the_album(monkeypatch):
    monkeypatch.setattr(album_batch, "STRAGGLER_WAIT_SEC", 0.0)
    monkeypatch.setattr(album_batch, "STRAGGLER_POLL_SEC", 0.05)
    snd = _Sender()
    alb = TurnAlbum(sender=snd, client=None, chat_id=-1, reply_to=7)
    slow = alb.reserve("art", "slow")
    alb.add_ready("web", "u1", _png(), name="1.jpg")
    alb.add_ready("web", "u2", _png(), name="2.jpg")
    await alb.seal()  # timer polls every 5 s; with zero wait the ready pair leaves on the first poll
    for _ in range(80):
        if snd.albums:
            break
        await asyncio.sleep(0.1)
    assert snd.albums and snd.albums[0]["n"] == 2
    mid, _ = await alb.fulfil(slow, _png(), name="s.png")
    assert mid == snd.singles[-1]["id"], "the late art is sent alone"


def test_album_photo_bytes_makes_safe_jpeg():
    out = Image.open(io.BytesIO(album_photo_bytes(_png(size=(6000, 50), mode="RGBA"))))
    assert out.format == "JPEG" and max(out.size) <= 2560 and max(out.size) <= 20 * min(out.size) + 20


def test_other_topic_rows_are_marked_in_history_and_live_tail():
    rows = [
        {"msg_id": 26836, "ts": 1796538414, "sender_id": 7000000001, "sender_name": "Славик", "is_bot": 1, "thread_id": 8807,
         "text": "Ещё Тейо и Маккуин", "media_type": "photo", "media_desc": "веб-картинка"},
        {"msg_id": 26830, "ts": 1796538366, "sender_id": 1000000001, "sender_name": "Owner", "is_bot": 0, "thread_id": 6528,
         "text": "Славик найди новые куча антов"},
    ]
    marked = mark_other_topic_rows(rows, 6528)
    assert marked[0].get("_other_topic") and not marked[1].get("_other_topic") and "_other_topic" not in rows[0]
    assert mark_other_topic_rows(rows, 0) is rows
    lines = format_history_lines(sorted(marked, key=lambda r: r["ts"]))
    assert any("#26836" in ln and "другой раздел форума #8807" in ln for ln in lines)
    asm = assemble_chat_messages(static_sys="s", dyn_ctx="d", recent_msgs=sorted(marked, key=lambda r: r["ts"]),
                                 sender_name="Owner", msg_id=26830, trigger_text="x")
    blob = "\n".join(str(m.get("content")) for m in asm.messages)
    assert "#26836, другой раздел форума #8807" in blob


def test_compressed_memory_keeps_real_source_and_authors():
    fold = {
        754879: {"msg_id": 754879, "sender_id": 1000001359, "sender_name": "member05", "text": "а оно отправило", "ts": 10.0, "is_bot": 0},
        754870: {"msg_id": 754870, "sender_id": 777, "sender_name": "Хонда", "text": "у меня канал с ассоциациями", "ts": 5.0, "is_bot": 0},
    }
    pv = _compress_item_provenance([754870, 999999], fold, 754879)
    assert pv["source_msg_id"] == 754870 and pv["speaker_user_id"] == 777 and pv["people"] == [777]
    assert "#754870 Хонда: у меня канал" in pv["snippet"] and pv["authored_at"] == 5.0
    none = _compress_item_provenance([123], fold, 754879)
    assert none["source_msg_id"] == 754879 and none["speaker_user_id"] == 0
    items = MemoryManager._sanitize_palace_items([{"hall": "facts", "quote": "У Хонды есть канал с ассоциациями", "src": ["#754870", 1]}])
    assert items[0]["src"] == [754870, 1]


async def test_story_is_unwrapped_to_its_real_media():
    from telethon.tl.types import MessageMediaStory, PeerUser

    photo = SimpleNamespace(kind="photo")
    story_item = SimpleNamespace(media=photo)

    class _Client:
        async def get_input_entity(self, peer):
            return peer

        async def __call__(self, req):
            assert req.id == [42]
            return SimpleNamespace(stories=[story_item])

    msg = SimpleNamespace(media=MessageMediaStory(peer=PeerUser(5), id=42))
    out = await unwrap_story_media(_Client(), msg)
    assert out.media is photo
    plain = SimpleNamespace(media="x")
    assert (await unwrap_story_media(_Client(), plain)).media == "x"


def test_art_participants_are_only_named_ones_and_tools_described():
    import inspect

    from slavik_bot.tool_domains import dispatch, schemas

    src = inspect.getsource(dispatch)
    # v14: nobody is scanned out of the request at all, only the people Slavik named get into the picture
    assert "extract_requested_participants" not in src and 'f"{c.trigger_text} {prompt}"' not in src
    assert "MAX_ART_JOBS_PER_TURN" in src and "лимит: 1 арт за ход" not in src
    s_src = inspect.getsource(schemas)
    assert '"move_to_topic": {"type": "integer"}' in s_src and "До 6 за ход" in s_src


async def test_move_own_messages_to_topic_then_delete_here(tmp_path):
    from pathlib import Path

    from slavik_bot.config import Settings
    from slavik_bot.db import Database
    from slavik_bot.tools import ToolContext, ToolExecutor

    s = Settings()
    s.db_path = Path(tmp_path) / "m.db"
    s.owner_id = 1000000001
    db = Database(s.db_path)
    await db.connect()
    cid, me_id = -100888, 7000000001
    try:
        for mid in (26836, 26838, 26839):
            await db.save_message(chat_id=cid, msg_id=mid, sender_id=me_id, sender_name="Славик", sender_username="",
                                  reply_to_msg_id=26829, text="", media_type="photo", media_desc=f"веб-картинка {mid}",
                                  is_bot=True, max_keep=1000, thread_id=8807)
        calls: dict = {}

        class _Upd:
            def __init__(self, i):
                self.message = SimpleNamespace(id=i)

        class UpdateNewChannelMessage(_Upd):
            pass

        class _Client:
            async def get_me(self):
                return SimpleNamespace(id=me_id, username="slavik_userbot")

            async def get_messages(self, chat_id, ids=None, limit=None):
                return [SimpleNamespace(id=i, sender_id=me_id, reply_to=None, date=None) for i in ids]

            async def get_input_entity(self, x):
                return x

            async def __call__(self, req):
                calls["fwd"] = (list(req.id), req.top_msg_id, req.drop_author)
                return SimpleNamespace(updates=[UpdateNewChannelMessage(i) for i in (26901, 26902, 26903)])

            async def delete_messages(self, chat_id, ids):
                calls["deleted"] = list(ids)

        class _Sender:
            async def run_action_safe(self, chat_id, factory, remember_own=True):
                return await factory()

        ctx = ToolContext(client=_Client(), db=db, llm=None, memory=None, quotas=None, sender=_Sender(), art=None, fish=None,
                          sandbox=None, settings=s, chat={"chat_id": cid}, chat_id=cid, msg_id=26848, sender_id=1000000001,
                          sender_name="Owner")
        out = await ToolExecutor(ctx)._do_delete_my_messages([26836, 26838, 26839], move_to_topic=7931)
        assert calls["fwd"] == ([26836, 26838, 26839], 7931, True)
        assert calls["deleted"] == [26836, 26838, 26839]
        assert "Перенёс 3 в раздел #7931 (там #26901–#26903)" in out
        row = await db.get_message_by_id(cid, 26902)
        assert row and int(row["thread_id"]) == 7931 and "перенесено из #26838" in row["media_desc"]
    finally:
        await db.close()
