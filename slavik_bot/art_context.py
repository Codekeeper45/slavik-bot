"""Conversation evidence for explicit visual sources. No inference from order text."""
from __future__ import annotations

import json

from .art_spec import ArtBrief, ArtSource


async def collect_reference_event_context(
    db, dest_chat_id: int, ref_entries: list[dict], *, allowed_chat_ids=(), neighbor_radius: int = 2,
    order_msg_ids=None,
) -> tuple[str, list[ArtSource]]:
    allowed = {dest_chat_id, *map(int, allowed_chat_ids or ())}
    selected = {}
    for entry in ref_entries:
        kind = entry.get("kind")
        if kind not in ("chat_msg", "vault"):
            continue
        cid = int(entry.get("chat_id") or entry.get("source_chat_id") or dest_chat_id)
        mid = int(entry.get("msg_id" if kind == "chat_msg" else "source_msg_id") or 0)
        if cid in allowed and mid > 0:
            selected.setdefault((cid, mid), []).append(entry.get("slot"))
    if order_msg_ids is None and any(cid == dest_chat_id for cid, _ in selected):
        from .art_base import ORDER_CONTEXT_LINES
        order_msg_ids = {r["msg_id"] for r in await db.get_recent_messages(dest_chat_id, limit=ORDER_CONTEXT_LINES)}

    rows = {}
    for cid, mid in selected:
        row = await db.get_message_by_id(cid, mid)
        if not row:
            continue
        rows[cid, mid] = row
        if cid == dest_chat_id and mid in (order_msg_ids or ()):
            continue
        parent = row.get("reply_to_msg_id")
        if parent and (cid, parent) not in rows:
            reply = await db.get_message_by_id(cid, parent)
            if reply:
                rows[cid, parent] = reply
        if neighbor_radius > 0:
            for neighbor in await db.art_message_neighbors(cid, mid, row.get("thread_id") or 0, neighbor_radius):
                rows[cid, neighbor["msg_id"]] = neighbor

    sources, lines = [], []
    for (cid, mid), row in sorted(rows.items()):
        slots = [s for s in selected.get((cid, mid), []) if s is not None]
        sources.append(ArtSource(
            source_id=f"chat:{cid}:{mid}", kind="chat_msg", chat_id=cid, msg_id=mid,
            author_id=row.get("sender_id"), observed_at=row.get("ts"),
            access_scope="local" if cid == dest_chat_id else "shared_group",
            metadata=dict(slots=slots, reply_to_msg_id=row.get("reply_to_msg_id")),
        ))
        # Persist pointers only. Quote the actual transcript for this director call.
        facts = dict(slots=slots, author=row.get("sender_name"), sender_id=row.get("sender_id"),
                     reply_to=row.get("reply_to_msg_id"), text=row.get("text"),
                     media_type=row.get("media_type"), media_desc=row.get("media_desc"))
        lines.append(f"чат {cid} #{mid} " + json.dumps(facts, ensure_ascii=False))
    return ("\n".join(["УЛИКИ ИЗ ВЫБРАННЫХ ИСТОЧНИКОВ", *lines]) if lines else "", sources)


async def prepare_art_brief(db, chat_id, entries, *, user_id, request, interpretation,
                            allowed_chat_ids=(), order_msg_ids=(), msg_id=None):
    evidence, sources = await collect_reference_event_context(
        db, chat_id, entries, allowed_chat_ids=allowed_chat_ids, order_msg_ids=order_msg_ids)
    brief = ArtBrief(original_request=request, agent_interpretation=interpretation,
                     request_source=ArtSource(kind="chat_msg", chat_id=chat_id, msg_id=msg_id, author_id=user_id),
                     conversation_sources=sources)
    return evidence, brief


async def visual_forms_context(db, chat_id, *, allowed_chat_ids=()):
    if not hasattr(db, "list_art_visual_forms"):
        return ""
    scopes = [chat_id]
    if chat_id > 0:
        scopes.extend(int(cid) for cid in allowed_chat_ids or () if int(cid) < 0)
    lines = []
    for cid in dict.fromkeys(scopes):
        for row in await db.list_art_visual_forms(cid, limit=None):
            facts = {k: row[k] for k in ("form_id", "subject_id", "label", "origin_kind", "traits")}
            source = row["source"]
            if isinstance(source, dict):
                origin = int(source.get("chat_id") or source.get("source_chat_id") or cid)
                if origin not in scopes:
                    continue
                facts["source"] = {k: source[k] for k in ("chat_id", "msg_id", "media_id", "artifact_id",
                                                         "source_chat_id", "source_msg_id") if source.get(k)}
            lines.append(f"чат {cid} " + json.dumps(facts, ensure_ascii=False))
    return "\n".join(["Зафиксированные визуальные формы по чатам (генерации не заменяют оригинал):",
                      *lines]) if lines else ""
