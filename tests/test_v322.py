"""Checks for the v32.2 retrieval, media and creative-advisor boundaries."""

import asyncio
import io
import json
import shutil
import subprocess
from types import SimpleNamespace as NS

import pytest

from slavik_bot.art_evidence import concepts
from slavik_bot.context_threads import edit_map, previous_media_request
from slavik_bot.db import Database
from slavik_bot.tool_domains.chat_history_digest import run_chat_digest
from slavik_bot.tool_domains.primitives import read_document_range, _archive_index
from slavik_bot.tool_domains.toster_archive import TosterArchive
from slavik_bot.tools import ToolExecutor
from slavik_bot.vector_memory import HybridVectorMemory
from test_v317_background_delegation import _make_ctx


async def test_embedding_cancel_releases_waiter():
    start = asyncio.Event()

    async def embed(*args, **kwargs):
        start.set()
        await asyncio.Event().wait()

    vm = HybridVectorMemory(None, NS(embed_texts=embed))
    first = asyncio.create_task(vm._get_query_vector("кофе с молоком"))
    await start.wait()
    other = asyncio.create_task(vm._get_query_vector("кофе с молоком"))
    await asyncio.sleep(0)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert await asyncio.wait_for(other, 1) is None
    assert not vm._query_embed_inflight


def test_literal_title_does_not_mix_unrelated_videos():
    vids = {
        "1": {"title": "Игра (8 нейросетей)", "upload_date": "20260201"},
        "2": {"title": "Нейросетей много 8 марта", "upload_date": "20260202"},
    }
    assert TosterArchive._filter_videos(vids, "«8 нейросетей»", "", "") == ["1"]
    assert TosterArchive._filter_videos(vids, "8 нейросетей", "", "") == ["1", "2"]


async def test_storage_author_topic_and_gif_preview(tmp_path):
    db = Database(tmp_path / "test.db")
    await db.connect()
    try:
        for mid, uid, topic in [(1, 3, 5), (3, 2, 5), (5, 3, 4)]:
            await db.save_message(
                -10, mid, uid, "Участник", "", None, "заказ", thread_id=topic
            )
            await db.save_message(
                -10, mid + 1, 1, "Бот", "", mid, "принял", is_bot=True, thread_id=topic
            )
        text = await previous_media_request(
            db, -10, 3, 5, dict(msg_id=7, reply_to_msg_id=2)
        )
        assert "#1 " in text and "#3 " not in text and "#5 " not in text
        for cid in [-10, 3]:
            await db.save_turn_trace(
                chat_id=cid,
                user_id=3,
                trigger_msg_id=7,
                model="test",
                steps=[],
                prompt_tokens=1,
                cached_tokens=0,
                completion_tokens=1,
                total_ms=1,
                trigger_text="я" * 3900,
            )
        assert dict(
            await db.conn.execute_fetchall(
                "select chat_id,length(trigger_text) from turn_traces"
            )
        ) == {-10: 3900, 3: 0}
        ctx = _make_ctx(tmp_path, chat_id=-10)
        ctx.db = db
        for cid in (-10, -20):
            await db.upsert_saved_gif(
                -cid,
                1,
                "",
                chat_scope=cid,
                source="chat",
                description=f"попкорн {cid}",
                vision_done=1,
            )
        ex = ToolExecutor(ctx)
        out = await ex.execute_outcome(
            "send_sticker", {"kind": "gif", "query": "попкорн", "preview": True}
        )
        assert "попкорн -10" in out.display_out and "попкорн -20" not in out.display_out
        assert not ctx.sent_msg_ids_in_turn
    finally:
        await db.close()


def test_edit_sequence():
    rows = [
        dict(
            msg_id=i,
            edit_mode=True,
            refs=[dict(kind="chat_msg", msg_id=base), dict(kind="avatar", user_id=42)],
        )
        for i, base in [(10, 5), (11, 6), (12, 10)]
    ]
    assert edit_map(rows).endswith("#5 → #10, #6 → #11, #10 → #12")


async def test_document_range_unaligned_and_short_tail():
    payload = bytes(range(256)) * 60

    class Stream:
        def __init__(self, doc, offset, file_size):
            assert offset % 4096 == 0
            self.start = offset

        async def __aiter__(self):
            for i in range(self.start, len(payload), 512):
                yield payload[i : i + 512]

        async def close(self):
            pass

    c = NS(iter_download=Stream)
    doc = NS(size=len(payload))
    for start in [0, 4097, len(payload) - 10]:
        assert (
            await read_document_range(c, doc, start, 731)
            == payload[start : start + 731]
        )
    with pytest.raises(ValueError):
        await read_document_range(c, doc, -1, 1)


@pytest.mark.skipif(not shutil.which("7z"), reason="7z unavailable")
def test_sparse_directory_133mb(tmp_path):
    f = tmp_path / "sample.bin"
    with f.open("wb") as stream:
        stream.truncate(133 * 1024**2)
    archive = tmp_path / "test.7z"
    subprocess.run(
        ["7z", "a", "-mx=0", str(archive), str(f)],
        check=True,
        stdout=subprocess.DEVNULL,
    )
    with archive.open("rb") as stream:
        head = stream.read(4096)
        stream.seek(-(1024**2), io.SEEK_END)
        tail = stream.read()
    assert "sample.bin" in _archive_index(head, tail, archive.stat().st_size, 1000)


async def test_director_alternatives_are_exclusive(tmp_path):
    db = Database(tmp_path / "test.db")
    await db.connect()
    try:

        async def idea(order):
            return "ромашки"

        chat = dict(chat_id=-10)
        assert (
            await concepts(db, NS(muse_idea=idea), chat, "лето", composition="muse")
            == "ромашки"
        )
        assert not await concepts(db, None, chat, "лето", composition="solo")
        assert not await concepts(
            db, None, dict(chat_id=10), "лето", composition="muse"
        )
        await db.set_setting("art_concepts_enabled", "0")
        assert not await concepts(db, None, chat, "лето", composition="muse")
    finally:
        await db.close()


async def test_digest_disjoint_gaps():
    class Executor:
        ctx = NS(
            chat_id=-10,
            thread_id=0,
            chat={"aux_model_override": "test"},
            turn_id="test",
        )

        def _resolve_time_bounds(self, **kw):
            return None, None, ""

        async def _resolve_topic_ids(self, ids):
            return [], {}

        async def _fetch_tg_history(self, **kw):
            return [
                dict(msg_id=i, ts=123, text="а" * 300) for i in range(1, 172)
            ], "группа"

        async def _search_fallback_models(self):
            return []

        async def score_chat_chunks(self, chunks, *a, **kw):
            return [(0, 1), (2, 1)], dict(model="test")

        async def chat_complete(self, messages, **kw):
            if any(f"[#{i} " in messages[0]["content"] for i in (60, 170)):
                raise RuntimeError("model is down")
            return dict(content="сводка")

    ex = Executor()
    ex.ctx.llm = ex
    result = await run_chat_digest(ex, limit=300, focus="события")
    assert "ЧАСТИЧНЫЙ" in result and ", #" in result and "before_id=" in result
    assert "укорочено до 260 символов" in result
