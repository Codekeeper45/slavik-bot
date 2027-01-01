"""Attribution for visible local memories in a Telegram turn."""

import logging
import sqlite3
from datetime import datetime, timedelta, timezone

TZ = timezone(timedelta(hours=5))


def sources(items, visible, evidence, now):
    """Annotate already visible local facts. A speaker need not be the subject."""
    result = []
    seen = set()
    for i in items:
        ref = f"M-{i['id']}"
        if (
            ref not in visible
            or i.get("is_federated")
            or i.get("authored_at", 0) > now
            or ref in seen
        ):
            continue
        e = evidence.get(i["id"])
        if not e or e["ts"] > now:
            continue
        subject = i.get("subject_user_id") or "?"
        stamp = datetime.fromtimestamp(e["ts"], TZ).strftime("%d.%m.%y %H:%M")
        result.append(
            f"{ref} · #{e['msg_id']} · {stamp} · автор {e['sender_id']} · о ком {subject}"
        )
        seen.add(ref)
    return "\n".join(result)


async def origins(db, recall, chat_id, msg_id, now):
    if not recall or chat_id >= 0 or not msg_id:
        return "", []
    try:
        visible = set(recall.shown_refs)
        items = [
            i
            for i in recall.facts_situations
            if not i.get("is_federated") and f"M-{i['id']}" in visible
        ]
        if not items:
            return "", []
        marks = ",".join("?" for _ in items)
        async with db.ro_conn.execute(
            # CROSS JOIN and +chat_id keep the lookup on these few facts. Left to itself SQLite walks the whole chat.
            f"""SELECT e.item_version_id, m.msg_id, m.ts, m.sender_id
            FROM memory_evidence e CROSS JOIN messages m USING(chat_id,msg_id)
            WHERE e.item_version_id IN ({marks}) AND +e.chat_id=?
              AND m.msg_id<? AND m.ts<=? AND e.created_at<=?
              AND e.speaker_user_id=m.sender_id AND m.is_bot=0 AND e.polarity>0
            ORDER BY m.ts,m.msg_id""",
            [i["id"] for i in items] + [chat_id, msg_id, now, now],
        ) as cur:
            evidence = {r["item_version_id"]: r for r in await cur.fetchall()}
        return sources(items, visible, evidence, now), [
            r["msg_id"] for r in evidence.values()
        ]
    except (
        sqlite3.Error,
        ValueError,
        KeyError,
        OverflowError,
        TypeError,
        OSError,
    ) as exc:
        logging.getLogger(__name__).debug(
            "Voice sources unavailable (%s)", type(exc).__name__
        )
        return "", []
