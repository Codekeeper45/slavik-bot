"""Stream moment finder: index rows → find + minute refinement → timecoded link (real DB, fake models)."""
from __future__ import annotations

import json
import shutil
import subprocess
import types
from pathlib import Path

import pytest

from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.stream_moments import StreamMoments, fmt_ts


@pytest.mark.asyncio
async def test_find_refines_to_minute_and_builds_timecode(tmp_path: Path):
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg missing")
    settings = Settings(db_path=tmp_path / "sm.db", owner_id=1)
    db = Database(settings.db_path)
    await db.connect()
    try:
        calls: list[str] = []

        async def chat_complete(messages, **kw):
            body = messages[-1]["content"]
            calls.append(body[:40])
            if "по минутам" in body:
                return {"content": json.dumps({"minute": 3, "minutes_long": 1, "quote": "мафия это клод"})}
            return {"content": '[{"seg_idx": 1, "quote": "клод мафия", "why": "обвинение"}]'}

        async def transcribe_audio(raw, mime_type="audio/ogg", model=None):
            return "кусок текста"

        llm = types.SimpleNamespace(chat_complete=chat_complete, transcribe_audio=transcribe_audio)
        sm = StreamMoments(settings, db, llm, cache_dir=tmp_path / "cache")
        await sm._ensure_schema()
        url = "https://www.youtube.com/watch?v=abc"
        key = "k1"
        await db.conn.execute(
            "INSERT INTO media_sources(source_key, url, title, duration, status) VALUES (?,?,?,?, 'done')",
            (key, url, "Нейромафия", 1800.0),
        )
        for i in range(3):
            await db.conn.execute(
                "INSERT INTO media_transcripts VALUES (?,?,?,?,?)", (key, i, i * 600.0, (i + 1) * 600.0, f"текст {i}")
            )
        await db.conn.commit()
        seg_dir = tmp_path / "cache" / key / "seg"
        seg_dir.mkdir(parents=True)
        subprocess.run(
            ["ffmpeg", "-nostdin", "-y", "-f", "lavfi", "-i", "anullsrc=r=16000:cl=mono", "-t", "600", "-c:a", "libopus",
             "-b:a", "16k", str(seg_dir / "s0001.ogg")], check=True, capture_output=True,
        )
        res = await sm.find(key, "где Клода назвали мафией")
        m = res["moments"][0]
        assert m["seg_idx"] == 1 and m["precision"] == "±1 мин"
        assert m["start"] == 600 + 3 * 60 and m["end"] == 600 + 4 * 60
        assert m["start_ts"] == fmt_ts(780) and m["link"].endswith("t=780")
        assert m["quote"] == "мафия это клод"

        st = await sm.status("nope")
        assert st["ok"] is False
        await db.conn.execute("UPDATE media_sources SET status='transcribing' WHERE source_key=?", (key,))
        await db.conn.commit()
        assert (await sm.find(key, "x"))["ok"] is False
    finally:
        await db.close()
