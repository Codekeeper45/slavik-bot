"""Facts shared by the dialogue, execution and delivery layers of a turn."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field

from telethon.tl.functions.messages import GetForumTopicsByIDRequest


def schema(name, description, props, required=()):
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": props,
                "required": list(required),
                "additionalProperties": False,
            },
        },
    }


DELIVERY = schema(
    "delivery_target",
    "Адрес последующих отправок и финала в этом чате до reset. Выбери тему или конкретный реплай "
    "до генерации. Источник запроса и область поиска сохраняются. General = 1.",
    {
        "topic_id": {"type": "integer", "minimum": 1},
        "reply_to_msg_id": {"type": "integer", "minimum": 1},
        "reset": {"type": "boolean"},
    },
)


def topic_of(msg):
    rt = getattr(msg, "reply_to", None)
    if not getattr(rt, "forum_topic", False):
        return 0
    tid = int(getattr(rt, "reply_to_top_id", 0) or getattr(rt, "reply_to_msg_id", 0) or 0)
    return 0 if tid == 1 else tid


@dataclass(frozen=True)
class Target:
    topic: int
    reply: int | None


async def resolve(client, chat_id, topic=None, reply=None):
    """Resolve against Telegram, including topics beyond the cached first page."""
    if topic is None and reply is None:
        raise ValueError("Нужна тема или сообщение")
    for n in (topic, reply):
        if n is not None and (type(n) is not int or n <= 0):
            raise ValueError("Нужен положительный ID")
    if reply:
        m = await client.get_messages(chat_id, ids=reply)
        if not m or getattr(m, "chat_id", None) != chat_id or m.id != reply:
            raise ValueError("Нет такого сообщения в этом чате")
        actual = topic_of(m)
        if topic is not None and actual != (0 if topic == 1 else topic) and reply != topic:
            raise ValueError(f"У сообщения другая тема ({actual or 1})")
        topic = topic or actual
    if topic:
        result = await client(GetForumTopicsByIDRequest(peer=chat_id, topics=[topic]))
        found = next((t for t in result.topics if t.id == topic and getattr(t, "title", "")), None)
        if not found or getattr(found, "closed", False) or getattr(found, "hidden", False):
            raise ValueError("Тема недоступна или закрыта")
    return Target(0 if topic == 1 else topic or 0, reply)


async def choose(c, args):
    if c.turn_album is not None:
        raise ValueError("Адрес альбома уже зафиксирован")
    if args.get("reset") is True:
        c.target = None
    else:
        target = await resolve(c.client, c.chat_id, args.get("topic_id"), args.get("reply_to_msg_id"))
        if target.reply and not c.is_owner:
            row = await c.db.get_message_by_id(c.chat_id, target.reply)
            if not row:
                m = await c.client.get_messages(c.chat_id, ids=target.reply)
                row = {
                    "sender_id": m.sender_id,
                    "sender_username": getattr(getattr(m, "sender", None), "username", ""),
                }
            if await c.db.is_user_ignored(row["sender_id"], row["sender_username"] or ""):
                raise PermissionError("Адресат недоступен")
        c.target = target
    return json.dumps(
        {
            "chat_id": c.chat_id,
            "topic_id": c.delivery_topic,
            "reply_to_msg_id": c.delivery_reply,
            "sent": False,
        }
    )


@dataclass
class TurnUpdates:
    """Mid-turn updates strictly scoped to edits of `#msg_id` and direct replies into this turn's thread.
    Standalone unlinked messages (`reply_to_msg_id` empty) are NOT injected here so separate queued requests
    from the same author (e.g. Geometry901 #234558 during #234556) are never answered twice."""

    cursor: int
    linked: set[int] = field(default_factory=set)
    original: str | None = None
    advisory: list[str] = field(default_factory=list)
    pending: list[str] = field(default_factory=list)
    new_ids: list[int] = field(default_factory=list)

    async def poll(self, c):
        row = await c.db.get_message_by_id(c.chat_id, c.msg_id)
        if row and row.get("sender_id") == c.sender_id:
            text = row.get("text") or ""
            if self.original is not None and text != self.original:
                self.pending.append(f"Правка #{c.msg_id} — {text}")
            self.original = text
        self.linked.update([c.msg_id, *c.sent_msg_ids_in_turn])
        while True:
            rows = await c.db.get_messages_since(c.chat_id, self.cursor)
            for row in rows:
                self.cursor = row["msg_id"]
                if (
                    row.get("sender_id") != c.sender_id
                    or row.get("is_bot")
                    or int(row.get("thread_id") or 0) != c.thread_id
                    or not row.get("reply_to_msg_id")
                    or row["reply_to_msg_id"] not in self.linked
                    or self.cursor in self.linked
                ):
                    continue
                self.linked.add(self.cursor)
                self.new_ids.append(self.cursor)
                self.pending.append(
                    f"#{self.cursor} → #{row['reply_to_msg_id']} — "
                    f"{row.get('text') or ''} {row.get('media_desc') or ''}"
                )
            if len(rows) < 500:
                break
        return "\n".join(self.pending)

    async def consume(self, c):
        text = await self.poll(c)
        self.advisory.clear()
        self.pending.clear()
        if text:
            c.trigger_text += "\n" + text
        return text


async def audit_receipts(client, chat_id, ids, target):
    """Distinguish unknown receipts from a confirmed mismatch. Never retry a send here."""
    evidence = {"expected_topic": target.topic, "expected_reply": target.reply, "sent_ids": ids, "ok": None}
    try:
        messages = await asyncio.wait_for(client.get_messages(chat_id, ids=ids), timeout=8)
        if len(messages) != len(ids) or not all(messages):
            await asyncio.sleep(0.6)
            messages = await asyncio.wait_for(client.get_messages(chat_id, ids=ids), timeout=8)
        if len(messages) != len(ids) or not all(messages):
            missing = [mid for idx, mid in enumerate(ids) if idx >= len(messages) or messages[idx] is None]
            evidence.update(reason="not_found_after_send", missing_ids=missing)
            return evidence
        actual = [
            {"id": m.id, "chat": m.chat_id, "topic": topic_of(m), "reply": getattr(m, "reply_to_msg_id", None)}
            for m in messages
        ]
        valid = all(
            a["id"] == mid and a["chat"] == chat_id and a["topic"] == target.topic
            for a, mid in zip(actual, ids)
        )
        evidence.update(
            actual=actual, ok=bool(valid and (not target.reply or actual[0]["reply"] == target.reply))
        )
    except Exception as exc:
        evidence["error"] = type(exc).__name__
    return evidence


def recall_brief(result, *, now=None):
    """Expose only memory refs visible to Terra. Keep the origin and avoid duplicate promises."""
    import time

    if not result:
        return ""
    visible = set(result.shown_refs or ())
    lines = []
    for item in result.open_loops[:2]:
        ref = f"O-{item['id']}"
        if ref in visible:
            lines.append(f"[{ref} · исход неизвестен] {item['statement'][:120]}")
    seen = {r.get("statement", "").strip().casefold() for r in result.open_loops[:2] if f"O-{r['id']}" in visible}
    for item in result.facts_situations[:5]:
        ref = f"M-{item['id']}"
        if ref not in visible:
            continue
        key = item["statement"].strip().casefold()
        if key in seen or item.get("superseded_by_id"):
            continue
        seen.add(key)
        origin = item.get("provenance") or "воспоминание"
        if item.get("kind"):
            origin += " · " + item["kind"]
        age = max(0, int(((time.time() if now is None else now) - item["authored_at"]) / 86400))
        source = " · другой чат" if item.get("is_federated") else ""
        lines.append(f"[{ref} · {origin} · {age} д. назад{source}] {item['statement'][:140]}")
    return "\n".join(lines)[:900]


def speaker_context(recent, sender_id, msg_id, thread_id, reply_to_id=None):
    """Point both models at the same speaker across interleaved talk, without assuming continuity."""
    refs = []
    between = []
    for row in (recent or [])[-16:]:
        mid = int(row.get("msg_id") or 0)
        if (not 0 < mid < msg_id or not sender_id or row.get("is_bot") or row.get("_other_topic")
                or int(row.get("thread_id") or 0) != int(thread_id or 0)):
            continue
        author = int(row.get("sender_id") or 0)
        if author == sender_id:
            parent = int(row.get("reply_to_msg_id") or 0)
            refs.append(f"#{mid}" + (f" (ответ на #{parent})" if parent else ""))
        elif author and reply_to_id and int(reply_to_id) < mid:
            between.append(f"#{mid}")
    lines = []
    if reply_to_id:
        parent_row = next((r for r in recent or () if r.get("msg_id") == reply_to_id), {})
        who = parent_row.get("sender_id")
        lines.append(f"#{msg_id} автор {sender_id}, тема {thread_id or 1}, ответ на #{reply_to_id}"
                     + (f" (автор {who})" if who else ""))
    if between:
        lines.append(f"Сейчас #{msg_id} отвечает на #{reply_to_id}. Между ними от других участников: "
                     + ", ".join(between[-4:]))
    if refs:
        lines.append(f"До #{msg_id} тот же автор в этой теме: " + ", ".join(refs[-3:]))
    return "\n".join(lines)
