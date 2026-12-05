"""/славик сброс wipes the chat archive, so it must require a fresh confirmation code and keep a backup."""
from __future__ import annotations

import gzip
import json
import re
import types
from pathlib import Path

import pytest

from slavik_bot.commands import CommandHandler
from slavik_bot.config import Settings
from slavik_bot.db import Database

OWNER = 1000000001
CID = -1009101


def _ev(mid: int, text: str):
    return types.SimpleNamespace(id=mid, chat_id=CID, raw_text=text, is_reply=False)


@pytest.mark.asyncio
async def test_reset_requires_code_and_writes_backup(tmp_path: Path):
    st = Settings(db_path=tmp_path / "r.db", session_path=tmp_path / "r.session", owner_id=OWNER)
    db = Database(st.db_path)
    await db.connect()
    try:
        await db.upsert_chat(CID, "Test", "group")
        for i in range(1, 6):
            await db.save_message(CID, i, 7, "Тая", "taya", None, f"msg {i}", ts=1_796_000_000 + i)
        await db.save_summary(CID, rolling_summary="старая выжимка", last_summarized_msg_id=5)

        replies: list[str] = []
        ch = CommandHandler(db=db, llm=None, memory=None, quotas=None, sender=None, art=None,  # type: ignore[arg-type]
                            fish=None, settings=st, started_at=0.0)  # type: ignore[arg-type]

        async def _capture(client, chat_id, msg, **kw):
            replies.append(msg)
        ch._send_cmd_reply = _capture  # type: ignore[method-assign]

        async def run(mid, text):
            return await ch.try_handle(None, _ev(mid, text), text, OWNER, "Owner", False, is_owner=True)

        # 1. Bare reset only warns: nothing deleted, warning states the archive size and a code.
        await run(1, "/славик сброс")
        assert (await db.count_chat_context(CID))["messages"] == 5
        assert "необратим" in replies[-1] and "<b>5</b>" in replies[-1]
        code = re.search(r"/славик сброс (\d{4})", replies[-1]).group(1)

        # 2. Wrong code cancels: still nothing deleted, and the old code is no longer valid.
        wrong = "0000" if code != "0000" else "1111"
        await run(2, f"/славик сброс {wrong}")
        assert (await db.count_chat_context(CID))["messages"] == 5
        await run(3, f"/славик сброс {code}")
        assert (await db.count_chat_context(CID))["messages"] == 5

        # 3. Fresh code confirms: archive wiped, backup holds every deleted row and the summary.
        await run(4, "/славик reset")
        code2 = re.search(r"/славик сброс (\d{4})", replies[-1]).group(1)
        await run(5, f"/славик reset {code2}")
        after = await db.count_chat_context(CID)
        assert after["messages"] == 0 and after["summary_chars"] == 0
        backups = list((tmp_path / "backups" / "chat_resets").glob(f"chat_{CID}_*.json.gz"))
        assert len(backups) == 1
        dump = json.loads(gzip.decompress(backups[0].read_bytes()))
        assert [m["msg_id"] for m in dump["messages"]] == [1, 2, 3, 4, 5]
        assert dump["chat_summaries"][0]["rolling_summary"] == "старая выжимка"

        # 4. Codes are per chat and expire.
        await run(6, "/славик сброс")
        code3 = re.search(r"/славик сброс (\d{4})", replies[-1]).group(1)
        ch._pending_resets[CID] = (code3, 0.0)  # expired
        await db.save_message(CID, 9, 7, "Тая", "taya", None, "new", ts=1_796_000_100)
        await run(7, f"/славик сброс {code3}")
        assert (await db.count_chat_context(CID))["messages"] == 1
    finally:
        await db.close()
