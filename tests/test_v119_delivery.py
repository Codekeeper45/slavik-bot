"""v11.9: a video counts as delivered only when Telegram confirmed it; finished renders that missed their turn
go out through the outbox; a missing font never kills a render."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace

from slavik_bot import media_outbox, video_director
from slavik_bot.sandbox_video_helpers import font_fallback


def test_fallback_never_trusts_a_printed_marker():
    src = Path(video_director.__file__).read_text(encoding="utf-8")
    assert '"FALLBACK_SENT" in fb_s' not in src
    code = video_director._FALLBACK_CODE.format(t0=0.0)
    assert "probe_media" in code and "_whole(f)" in code  # half-written renders are skipped
    assert "FALLBACK_SEND_FAILED" in code


def _bot(tmp_path: Path):
    sb = tmp_path / "sandbox"
    sb.mkdir()
    return SimpleNamespace(sandbox=SimpleNamespace(root_dir=sb))


def test_outbox_sends_once_and_files_the_result(tmp_path, monkeypatch):
    bot = _bot(tmp_path)
    root = media_outbox.outbox_dir(bot)
    media_outbox.enqueue_media(root, chat_id=-100, path="v.mp4", owner_ws=True, reply_to=7)
    calls = []

    async def fake_send(_bot, item):
        calls.append(item)
        return {"ok": True, "sent_msg_id": 99}

    monkeypatch.setattr(media_outbox, "_send_item", fake_send)
    out = asyncio.run(media_outbox.deliver_outbox_once(bot))
    assert len(out) == 1 and calls[0]["path"] == "v.mp4" and calls[0]["reply_to"] == 7
    assert not list(root.glob("*.json")) and not list(root.glob("*.sending"))
    done = list((root / "done").glob("*.json"))
    assert len(done) == 1 and json.loads(done[0].read_text())["result"]["sent_msg_id"] == 99
    assert asyncio.run(media_outbox.deliver_outbox_once(bot)) == []  # never sent twice


def test_outbox_failure_and_stale_items_go_to_failed(tmp_path, monkeypatch):
    bot = _bot(tmp_path)
    root = media_outbox.outbox_dir(bot)
    media_outbox.enqueue_media(root, chat_id=-100, path="bad.mp4", owner_ws=False)
    old = media_outbox.enqueue_media(root, chat_id=-100, path="old.mp4", owner_ws=False)
    item = json.loads(old.read_text())
    item["created"] = time.time() - 2 * media_outbox.OUTBOX_MAX_AGE_SEC
    old.write_text(json.dumps(item))

    async def fake_send(_bot, item):
        if item["path"] == "old.mp4":
            raise AssertionError("stale item must not be sent")
        raise RuntimeError("telegram down")

    monkeypatch.setattr(media_outbox, "_send_item", fake_send)
    asyncio.run(media_outbox.deliver_outbox_once(bot))
    failed = [json.loads(p.read_text()) for p in (root / "failed").glob("*.json")]
    assert sorted(f["path"] for f in failed) == ["bad.mp4", "old.mp4"]
    assert any("telegram down" in str(f["result"]) for f in failed)


def test_missing_font_falls_back_to_the_same_kind():
    got = font_fallback("/usr/share/fonts/truetype/dejavu/DejaVuSerif-NoSuchItalic.ttf").lower()
    assert got and ("italic" in got or "oblique" in got) and "serif" in got
    mono = font_fallback("/nowhere/SomeMono-Regular.ttf").lower()
    assert "mono" in mono or "ptm" in mono
