"""Selection and persisted anchors for the strided dialogue window."""
from __future__ import annotations

import asyncio
import time
from typing import Any


async def resolve_sliding_window(
    self,
    *,
    chat_id: int,
    thread_id: int = 0,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Cache-preserving strided dialogue sliding window (default 50 messages, stride 16 -> 50..66).

    Atomically selects messages and computes `earlier_count` from the SAME snapshot (never ID subtraction!).
    Persists a monotonic `anchor_msg_id` so consecutive turns simply append to the dialogue prefix
    (keeping bytes 100% identical across `stride` messages before advancing cleanly to the last `W` messages).
    Strictly zero DB writes when `dry_run=True`.
    """
    await self.ensure_schema()
    cid = int(chat_id)
    tid = int(thread_id or 0)
    pol = (await self.get_effective_policy(cid))["effective"]
    win_size = max(10, min(150, int(pol.get("dialogue_window_size", 50))))
    stride = max(0, min(40, int(pol.get("dialogue_window_stride", 16))))
    char_budget = max(12000, min(120000, int(pol.get("dialogue_window_char_budget", 42000))))
    fetch_lim = win_size + stride + 20

    ro = self.ro_conn
    mem_anchors = getattr(self, "_window_anchor_mem", None)
    if mem_anchors is None:
        mem_anchors = {}
        self._window_anchor_mem = mem_anchors
    cur_a = await ro.execute(
        "SELECT anchor_msg_id, window_size FROM chat_window_state WHERE chat_id = ? AND thread_id = ?",
        (cid, tid),
    )
    st_row = await cur_a.fetchone()
    mem_pair = mem_anchors.get((cid, tid))
    if mem_pair and (not st_row or int(mem_pair[0]) >= int(st_row["anchor_msg_id"] or 0)):
        saved_anchor, saved_wsize = int(mem_pair[0]), int(mem_pair[1])
    else:
        saved_anchor = int(st_row["anchor_msg_id"]) if st_row else 0
        saved_wsize = int(st_row["window_size"]) if st_row else win_size

    # Fetch latest (W + S + margin) messages chronologically in one query
    if tid > 0:
        cur_m = await ro.execute(
            """SELECT * FROM messages WHERE chat_id = ? AND COALESCE(thread_id, 0) = ?
               ORDER BY msg_id DESC LIMIT ?""",
            (cid, tid, fetch_lim),
        )
    else:
        cur_m = await ro.execute(
            "SELECT * FROM messages WHERE chat_id = ? ORDER BY msg_id DESC LIMIT ?",
            (cid, fetch_lim),
        )
    latest_desc = [dict(r) for r in await cur_m.fetchall()]
    latest_asc = list(reversed(latest_desc))

    if not latest_asc:
        return {
            "messages": [],
            "anchor_msg_id": 0,
            "first_msg_id": 0,
            "last_msg_id": 0,
            "window_count": 0,
            "earlier_count": 0,
            "window_size": win_size,
            "stride": stride,
            "char_budget": char_budget,
            "advanced": False,
        }

    # Filter by saved anchor if valid and policy window_size unchanged
    anchored_msgs = (
        [m for m in latest_asc if int(m.get("msg_id") or 0) >= saved_anchor]
        if (saved_anchor > 0 and saved_wsize == win_size)
        else []
    )

    # Estimate rendered footprint conservatively (matching prompt_assembler timestamps, names & reply snippets)
    def _est_chars(ms: list[dict[str, Any]]) -> int:
        total = 0
        for m in ms:
            rep_extra = 90 if m.get("reply_to_msg_id") else 0
            total += min(1350, len(str(m.get("text") or "")) + len(str(m.get("media_desc") or "")) + 115 + rep_extra)
        return total

    advanced = False
    if anchored_msgs and len(anchored_msgs) <= (win_size + stride) and _est_chars(anchored_msgs) <= char_budget:
        # Anchor holds! Prefix stays byte-stable for KV-cache reuse!
        # Make sure we still have at least win_size messages if the chat has enough history
        if len(anchored_msgs) >= min(win_size, len(latest_asc)):
            window_msgs = anchored_msgs
            new_anchor = saved_anchor
        else:
            window_msgs = latest_asc[-win_size:]
            new_anchor = int(window_msgs[0]["msg_id"])
            advanced = (new_anchor != saved_anchor)
    else:
        # Advance anchor cleanly to the last `win_size` messages (or fewer if char_budget exceeded)
        window_msgs = latest_asc[-win_size:]
        while len(window_msgs) > 12 and _est_chars(window_msgs) > char_budget:
            window_msgs = window_msgs[1:]
        new_anchor = int(window_msgs[0]["msg_id"])
        advanced = (new_anchor != saved_anchor)

    first_id = int(window_msgs[0]["msg_id"])
    last_id = int(window_msgs[-1]["msg_id"])

    # Exact earlier message count from DB (NEVER subtract msg_ids!)
    if tid > 0:
        cur_ec = await ro.execute(
            "SELECT COUNT(*) AS cnt FROM messages WHERE chat_id = ? AND COALESCE(thread_id, 0) = ? AND msg_id < ?",
            (cid, tid, first_id),
        )
    else:
        cur_ec = await ro.execute(
            "SELECT COUNT(*) AS cnt FROM messages WHERE chat_id = ? AND msg_id < ?",
            (cid, first_id),
        )
    ec_row = await cur_ec.fetchone()
    earlier_count = int(ec_row["cnt"] if ec_row else 0)

    if not dry_run and (advanced or not st_row):
        mem_anchors[(cid, tid)] = (new_anchor, win_size)
        _ts_now = time.time()

        async def _persist_anchor() -> None:
            try:
                async with self.db._write_lock:
                    await self.conn.execute(
                        """INSERT INTO chat_window_state(chat_id, thread_id, anchor_msg_id, window_size, updated_at)
                           VALUES(?, ?, ?, ?, ?)
                           ON CONFLICT(chat_id, thread_id) DO UPDATE SET
                             anchor_msg_id=excluded.anchor_msg_id, window_size=excluded.window_size, updated_at=excluded.updated_at""",
                        (cid, tid, new_anchor, win_size, _ts_now),
                    )
                    await self.conn.commit()
            except Exception:
                pass

        # Avoid stalling live pre-turn history reads for 25s behind a contested SQLite _write_lock!
        if self.db._write_lock.locked():
            asyncio.create_task(_persist_anchor(), name=f"win_anchor_{cid}_{tid}")
        else:
            await _persist_anchor()

    return {
        "messages": window_msgs,
        "anchor_msg_id": new_anchor,
        "first_msg_id": first_id,
        "last_msg_id": last_id,
        "window_count": len(window_msgs),
        "earlier_count": earlier_count,
        "window_size": win_size,
        "stride": stride,
        "char_budget": char_budget,
        "advanced": advanced,
    }
