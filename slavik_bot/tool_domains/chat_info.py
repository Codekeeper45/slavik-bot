"""Direct zero-Docker chat directory, participant list, admin roles, and cross-group metadata inspection (`chat_info`).

Solves incident sharysteam18/1/26955 (06.12.2026): previously `chat_info` / `chat_members` existed only inside the
Docker `python_repl` sandbox, so Slavik could not see full participant lists, user_ids for username-less mentions,
or the list of groups/chats he belongs to during normal conversation.

Privacy boundary (AGENTS.md Art. 4 & Art. 6):
- For Embro (`c.is_owner`): full visibility across all chats, groups, channels, and DMs Slavik is in.
- For non-owners (`not c.is_owner`): full visibility for the current chat + all groups/supergroups/channels Slavik
  is in, strictly EXCLUDING private DMs (`chat_type == 'dm'` / user dialogs) and private invite links.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Optional

log = logging.getLogger("slavik.chat_info")


def _fmt_mention(name: str, username: str, user_id: int) -> str:
    un = (username or "").strip().lstrip("@")
    if un:
        return f"@{un}"
    clean_nm = (name or f"user_{user_id}").replace("[", "(").replace("]", ")").strip()[:48] or f"id{user_id}"
    return f"[{clean_nm}](tg://user?id={int(user_id)})"


def _dialog_chat_type(ent: Any, is_user: bool = False, is_group: bool = False, is_channel: bool = False) -> str:
    if is_user:
        return "dm"
    if getattr(ent, "forum", False):
        return "forum"
    if is_channel and not getattr(ent, "megagroup", False) and not is_group:
        return "channel"
    if getattr(ent, "megagroup", False):
        return "supergroup"
    if is_group:
        return "group"
    return "chat"


async def _collect_my_chats(executor: Any, *, include_dms: bool, query: str = "", limit: int = 100) -> list[dict[str, Any]]:
    c = executor.ctx
    q_low = (query or "").strip().lower().lstrip("@")
    lim = max(1, min(150, int(limit or 100)))
    by_cid: dict[int, dict[str, Any]] = {}

    # 1. Seed from DB chats first (guaranteed fast metadata + enabled flags)
    try:
        db_chats = await c.db.list_chats() if c.db is not None else []
    except Exception:
        db_chats = []
    for ch in db_chats:
        cid = int(ch.get("chat_id") or 0)
        if not cid:
            continue
        ctype = str(ch.get("chat_type") or ("dm" if cid > 0 else "group")).lower()
        if ctype == "dm" and not include_dms:
            continue
        by_cid[cid] = {
            "chat_id": cid,
            "title": str(ch.get("title") or cid),
            "username": str(ch.get("username") or "").lstrip("@"),
            "chat_type": ctype,
            "enabled": bool(ch.get("enabled", 0)),
            "participants_count": None,
            "source": "db",
        }

    # 2. Enrich / discover live Telegram dialogs (catches chats where Slavik sits even if not enabled in DB!)
    if c.client is not None and hasattr(c.client, "iter_dialogs"):
        try:
            async for d in c.client.iter_dialogs(limit=150):
                ent = getattr(d, "entity", None)
                cid = int(getattr(d, "id", 0) or 0)
                if not cid:
                    continue
                is_u = bool(getattr(d, "is_user", False))
                if is_u and not include_dms:
                    continue
                ctype = _dialog_chat_type(
                    ent,
                    is_user=is_u,
                    is_group=bool(getattr(d, "is_group", False)),
                    is_channel=bool(getattr(d, "is_channel", False)),
                )
                prev = by_cid.get(cid) or {}
                title = (getattr(d, "name", None) or getattr(ent, "title", None) or prev.get("title") or str(cid)).strip()
                uname = (getattr(ent, "username", None) or prev.get("username") or "").strip().lstrip("@")
                p_cnt = getattr(ent, "participants_count", None)
                by_cid[cid] = {
                    "chat_id": cid,
                    "title": title,
                    "username": uname,
                    "chat_type": ctype,
                    "enabled": bool(prev.get("enabled", False)),
                    "participants_count": int(p_cnt) if p_cnt is not None else prev.get("participants_count"),
                    "source": "telegram",
                }
        except Exception as e:
            log.debug("iter_dialogs failed in chat_info: %s", e)

    rows = list(by_cid.values())
    if q_low:
        rows = [
            r for r in rows
            if q_low in str(r["title"]).lower()
            or q_low in str(r["username"]).lower()
            or q_low == str(r["chat_id"])
        ]
    # Current chat first, then enabled chats, then by participants_count / title
    rows.sort(
        key=lambda r: (
            0 if r["chat_id"] == int(c.chat_id) else 1,
            0 if r["enabled"] else 1,
            -(int(r["participants_count"] or 0)),
            str(r["title"]).lower(),
        )
    )
    return rows[:lim]


async def _resolve_target_chat(executor: Any, chat_query: str) -> tuple[Optional[int], Optional[dict[str, Any]], str]:
    """Resolve `chat_query` (empty = current chat, numeric ID, @username, or title substring) with DM privacy gate."""
    c = executor.ctx
    cq = str(chat_query or "").strip()
    if not cq:
        return int(c.chat_id), None, ""

    include_dms = bool(c.is_owner)
    # Direct numeric chat_id
    if cq.lstrip("-").isdigit():
        tid = int(cq)
        if tid == int(c.chat_id):
            return tid, None, ""
        if tid > 0 and not include_dms:
            return None, None, "ОТКАЗ: личные переписки (ЛС) других людей закрыты — доступны только чаты и группы."
        all_chats = await _collect_my_chats(executor, include_dms=include_dms, limit=150)
        hit = next((r for r in all_chats if r["chat_id"] == tid), None)
        if hit:
            return tid, hit, ""
        if c.is_owner:
            return tid, None, ""
        return None, None, f"Чат `{tid}` не найден среди чатов и групп, где состоит Славик."

    all_chats = await _collect_my_chats(executor, include_dms=include_dms, query=cq, limit=25)
    if not all_chats:
        # Distinguish private DM denial vs not found
        if not include_dms:
            dm_hits = await _collect_my_chats(executor, include_dms=True, query=cq, limit=5)
            if any(r["chat_type"] == "dm" for r in dm_hits):
                return None, None, "ОТКАЗ: это личная переписка (ЛС), а не группа — данные чужих ЛС закрыты."
        return None, None, f"Не нашёл чат/группу «{cq}» среди тех, где состоит Славик. Вызови chat_info(action='my_chats') для полного списка."
    # Prefer exact @username or exact title match
    cq_low = cq.lower().lstrip("@")
    exact = next(
        (r for r in all_chats if r["username"].lower() == cq_low or r["title"].lower() == cq_low),
        None,
    )
    picked = exact or all_chats[0]
    return int(picked["chat_id"]), picked, ""


async def _exec_chat_summary(executor: Any, target_cid: int, meta_hint: Optional[dict[str, Any]]) -> str:
    c = executor.ctx
    is_current = int(target_cid) == int(c.chat_id)
    ent = None
    about = ""
    p_cnt: Optional[int] = meta_hint.get("participants_count") if meta_hint else None
    admins_cnt: Optional[int] = None
    online_cnt: Optional[int] = None
    linked_id: Optional[int] = None
    slowmode: int = 0
    pinned_preview = ""
    is_forum = False
    ctype = (meta_hint or {}).get("chat_type") or ""
    title = (meta_hint or {}).get("title") or (str(c.chat.get("title") or "") if is_current else str(target_cid))
    uname = (meta_hint or {}).get("username") or (str(c.chat.get("username") or "") if is_current else "")

    if c.client is not None:
        try:
            ent = await c.client.get_entity(target_cid)
            title = (getattr(ent, "title", None) or f"{getattr(ent, 'first_name', '') or ''} {getattr(ent, 'last_name', '') or ''}".strip() or title)
            uname = (getattr(ent, "username", None) or uname or "").lstrip("@")
            is_forum = bool(getattr(ent, "forum", False))
            if getattr(ent, "participants_count", None) is not None:
                p_cnt = int(ent.participants_count)
            if not ctype:
                if is_forum:
                    ctype = "forum"
                elif getattr(ent, "megagroup", False):
                    ctype = "supergroup"
                elif getattr(ent, "broadcast", False):
                    ctype = "channel"
                else:
                    ctype = "group" if target_cid < 0 else "dm"
        except Exception as e:
            log.debug("get_entity failed chat=%s: %s", target_cid, e)

        try:
            from telethon.tl.functions.channels import GetFullChannelRequest
            from telethon.tl.functions.messages import GetFullChatRequest
            from telethon.tl.types import Channel, Chat

            if isinstance(ent, Channel):
                full = await c.client(GetFullChannelRequest(ent))
                fc = getattr(full, "full_chat", None)
                if fc is not None:
                    about = str(getattr(fc, "about", "") or "").strip()[:1000]
                    if getattr(fc, "participants_count", None) is not None:
                        p_cnt = int(fc.participants_count)
                    if getattr(fc, "admins_count", None) is not None:
                        admins_cnt = int(fc.admins_count)
                    if getattr(fc, "online_count", None) is not None:
                        online_cnt = int(fc.online_count)
                    linked_id = getattr(fc, "linked_chat_id", None)
                    slowmode = int(getattr(fc, "slowmode_seconds", 0) or 0)
                    pin_id = getattr(fc, "pinned_msg_id", None)
                    if pin_id:
                        try:
                            pm = await c.client.get_messages(target_cid, ids=int(pin_id))
                            if pm and getattr(pm, "raw_text", None):
                                pinned_preview = f"#{pin_id}: {str(pm.raw_text).replace(chr(10), ' ')[:200]}"
                        except Exception:
                            pinned_preview = f"#{pin_id}"
            elif isinstance(ent, Chat):
                full = await c.client(GetFullChatRequest(ent.id))
                fc = getattr(full, "full_chat", None)
                if fc is not None:
                    about = str(getattr(fc, "about", "") or "").strip()[:1000]
                    pts = getattr(getattr(fc, "participants", None), "participants", None)
                    if isinstance(pts, list):
                        p_cnt = len(pts)
        except Exception as e:
            log.debug("full chat fetch failed chat=%s: %s", target_cid, e)

    db_chat = (await c.db.get_chat(target_cid)) if c.db is not None else None
    lines = [
        f"Чат: «{title}»" + (f" (@{uname})" if uname else "") + f" | chat_id={target_cid}",
        f"Тип: {ctype or 'chat'}" + (" (форум с разделами)" if is_forum else ""),
    ]
    stats_bits = []
    if p_cnt is not None:
        stats_bits.append(f"участников: {p_cnt}")
    if admins_cnt is not None:
        stats_bits.append(f"админов: {admins_cnt}")
    if online_cnt is not None:
        stats_bits.append(f"онлайн: {online_cnt}")
    if slowmode:
        stats_bits.append(f"слоумод: {slowmode}с")
    if stats_bits:
        lines.append("Статистика Telegram: " + ", ".join(stats_bits))
    if about:
        lines.append(f"Описание/правила: {about}")
    if pinned_preview:
        lines.append(f"Закреп: {pinned_preview}")
    if linked_id:
        lines.append(f"Связанный канал/чат: {linked_id}")
    if db_chat and (is_current or c.is_owner):
        lines.append(
            f"Статус Славика в БД: {'включён' if db_chat.get('enabled') else 'выключен'} | "
            f"арт={'да' if db_chat.get('allow_art', 1) else 'нет'}, "
            f"голос={'да' if db_chat.get('allow_voice', 1) else 'нет'}, "
            f"стикеры={'да' if db_chat.get('allow_stickers', 1) else 'нет'}, "
            f"реакции={'да' if db_chat.get('allow_reactions', 1) else 'нет'}, "
            f"18+={'да' if db_chat.get('allow_nsfw', 0) else 'нет'}"
        )
        if c.is_owner and c.is_dm and int(c.chat_id) > 0 and db_chat.get("custom_note"):
            lines.append(f"Заметка Embro по чату: {str(db_chat['custom_note'])[:250]}")
    if is_forum and is_current and hasattr(executor, "_do_list_forum_topics"):
        try:
            topics = await executor._do_list_forum_topics(limit=20, force_refresh=False)
            if topics:
                tp_s = ", ".join(f"#{t['topic_id']} «{t['title']}»" for t in topics[:15])
                lines.append(f"Разделы форума ({len(topics)}): {tp_s}")
        except Exception:
            pass
    return "\n".join(lines)


async def _exec_members(
    executor: Any,
    target_cid: int,
    *,
    query: str = "",
    limit: int = 100,
    admins_only: bool = False,
) -> str:
    c = executor.ctx
    lim = max(1, min(200, int(limit or 100)))
    total_tg: Optional[int] = None
    if c.client is not None:
        try:
            ent = await c.client.get_entity(target_cid)
            if getattr(ent, "participants_count", None) is not None:
                total_tg = int(ent.participants_count)
        except Exception:
            pass

    restricted_note = ""
    members: list[dict[str, Any]] = []
    try:
        members = await executor._do_chat_members(
            query=query, limit=lim, admins_only=admins_only, target_chat_id=target_cid
        )
    except Exception as e:
        ename = type(e).__name__
        if "AdminRequired" in ename or "CHAT_ADMIN_REQUIRED" in str(e).upper():
            restricted_note = "Telegram скрыл полный список участников в этом чате (доступно только админам)."
        else:
            restricted_note = f"Не удалось получить список напрямую из Telegram ({ename})."

    # Honest fallback to active authors from local DB when Telegram restricts participant list
    source_lbl = "Telegram (живой список)"
    if not members and restricted_note and c.db is not None and not admins_only:
        source_lbl = "локальный архив сообщений (Telegram скрыл список)"
        q_low = (query or "").strip().lower().lstrip("@")
        cur = await c.db.ro_conn.execute(
            """
            SELECT sender_id, MAX(sender_name) AS nm, MAX(sender_username) AS un, COUNT(*) AS cnt
            FROM messages
            WHERE chat_id = ? AND sender_id > 0 AND is_bot = 0
            GROUP BY sender_id
            ORDER BY MAX(ts) DESC
            LIMIT ?
            """,
            (int(target_cid), lim),
        )
        for sid, nm, un, cnt in await cur.fetchall():
            nm_s = str(nm or sid)
            un_s = str(un or "").lstrip("@")
            if q_low and q_low not in nm_s.lower() and q_low not in un_s.lower():
                continue
            members.append({
                "user_id": int(sid),
                "name": nm_s,
                "username": un_s,
                "is_bot": False,
                "is_admin": False,
                "role": "member",
                "custom_title": "",
                "anonymous": False,
                "status": "",
                "mention": _fmt_mention(nm_s, un_s, int(sid)),
                "msg_count": int(cnt),
            })

    if not members:
        return (restricted_note + " " if restricted_note else "") + (
            f"По фильтру «{query}» участников не найдено." if query else "Список участников пуст или недоступен."
        )

    header_bits = [f"Источник: {source_lbl}", f"показано: {len(members)}"]
    if total_tg is not None:
        header_bits.append(f"всего в чате: {total_tg}")
    if admins_only:
        header_bits.append("только админы")
    if query:
        header_bits.append(f"фильтр=«{query}»")
    lines = [
        ("Участники чата" if not admins_only else "Администраторы чата")
        + f" ({', '.join(header_bits)}). Для упоминания людей без @username используй формат `[Имя](tg://user?id=ID)` — Telegram сделает кликабельный пинг!"
    ]
    if restricted_note:
        lines.append(f"⚠️ {restricted_note}")
    aliases = {}
    if getattr(c.db, "conn", None):
        from ..search_notebook import ensure_search_tables
        await ensure_search_tables(c.db)
        ids = [int(m.get("user_id") or 0) for m in members]
        cur = await c.db.ro_conn.execute(
            "SELECT user_id,aliases_json,prev_names FROM chat_people_directory WHERE chat_id=? "
            f"AND user_id IN ({','.join('?' for _ in ids)})", (target_cid, *ids))
        for uid, raw, prev in await cur.fetchall():
            names = []
            for value in (raw, prev):
                try:
                    data = json.loads(value or "[]")
                except ValueError:
                    continue
                if isinstance(data, list):
                    names.extend(n for n in data if isinstance(n, str) and n)
            aliases[uid] = list(dict.fromkeys(names))
    for m in members:
        uid = int(m.get("user_id") or 0)
        nm = str(m.get("name") or uid)
        un = str(m.get("username") or "").lstrip("@")
        mention = m.get("mention") or _fmt_mention(nm, un, uid)
        tags: list[str] = []
        known = [a for a in aliases.get(uid, ()) if a not in (nm, un)]
        if known:
            tags.append("имена в архиве: " + ", ".join(known[:6]))
        role = str(m.get("role") or "member")
        if role == "creator":
            tags.append("создатель")
        elif role == "admin" or m.get("is_admin"):
            ct = str(m.get("custom_title") or "").strip()
            tags.append(f"админ: {ct}" if ct else "админ")
        if m.get("anonymous"):
            tags.append("аноним")
        if m.get("is_bot"):
            tags.append("бот")
        if m.get("is_premium"):
            tags.append("premium")
        st_s = str(m.get("status") or "").strip()
        if st_s:
            tags.append(st_s)
        if m.get("msg_count"):
            tags.append(f"сообщ: {m['msg_count']}")
        tag_part = f" [{', '.join(tags)}]" if tags else ""
        lines.append(f"• {nm} | {mention} | id={uid}{tag_part}")
    return "\n".join(lines)


async def _exec_user_profile(executor: Any, target_cid: int, target: str) -> str:
    c = executor.ctx
    is_current = int(target_cid) == int(c.chat_id)
    tgt = str(target or "sender").strip()
    uid, dname, uname = await executor._resolve_user(tgt)
    bio = ""
    is_premium = False
    is_bot = False
    has_avatar = False
    status_name = ""
    if c.client is not None and uid > 0:
        try:
            from telethon.tl.functions.users import GetFullUserRequest

            fu = await c.client(GetFullUserRequest(uid))
            bio = str(getattr(fu.full_user, "about", "") or "").strip()[:400]
            u_obj = next((u for u in (getattr(fu, "users", None) or []) if int(u.id) == uid), None)
            if u_obj is not None:
                is_premium = bool(getattr(u_obj, "premium", False))
                is_bot = bool(getattr(u_obj, "bot", False))
                has_avatar = bool(getattr(u_obj, "photo", None))
                st = getattr(u_obj, "status", None)
                status_name = type(st).__name__.replace("UserStatus", "").lower() if st else ""
                fn = f"{getattr(u_obj, 'first_name', '') or ''} {getattr(u_obj, 'last_name', '') or ''}".strip()
                if fn:
                    dname = fn
                if getattr(u_obj, "username", None):
                    uname = str(u_obj.username).lstrip("@")
        except Exception as e:
            log.debug("GetFullUserRequest failed uid=%s: %s", uid, e)

    mention = _fmt_mention(dname, uname, uid)
    lines = [f"Профиль участника: {dname} | {mention} | id={uid}"]
    flags = []
    if is_bot:
        flags.append("бот")
    if is_premium:
        flags.append("Telegram Premium")
    if has_avatar:
        flags.append("есть аватар")
    if status_name:
        flags.append(f"статус: {status_name}")
    if flags:
        lines.append("Атрибуты: " + ", ".join(flags))
    if bio:
        lines.append(f"Био: {bio}")
    if c.db is not None and (is_current or c.is_owner):
        try:
            cur = await c.db.ro_conn.execute(
                "SELECT COUNT(*) FROM messages WHERE chat_id = ? AND sender_id = ?", (int(target_cid), int(uid))
            )
            row = await cur.fetchone()
            if row and int(row[0] or 0) > 0:
                lines.append(f"Сообщений в локальном архиве этого чата: {int(row[0])}")
        except Exception:
            pass
    if is_current and c.memory_engine is not None:
        try:
            port = await c.memory_engine.get_user_portrait(c.chat_id, uid)
            if port and port.get("portrait"):
                lines.append(f"Портрет в памяти: {str(port['portrait'])[:300]}")
            facts = await c.memory_engine.get_active_facts_for_user(c.chat_id, uid, limit=6)
            if facts:
                lines.append("Факты в памяти: " + "; ".join(str(f["statement"])[:100] for f in facts))
        except Exception:
            pass
    return "\n".join(lines)


async def _exec_self_state(executor: Any) -> str:
    """Factual runtime state snapshot for the current chat (zero secrets, URLs, raw errors, custom_note, or group OWNER)."""
    c = executor.ctx
    cid = int(c.chat_id)
    is_dm = bool(c.is_dm or cid > 0)
    db_chat: dict[str, Any] = dict(c.chat or {})
    if c.db is not None and hasattr(c.db, "get_chat"):
        try:
            fresh = await c.db.get_chat(cid)
            if fresh:
                db_chat = dict(fresh)
        except Exception:
            pass

    persona_id = str(db_chat.get("persona_id") or "slavik")
    persona_name = persona_id
    if c.db is not None and hasattr(c.db, "get_persona"):
        try:
            prow = await c.db.get_persona(persona_id)
            if prow and prow.get("name"):
                persona_name = str(prow["name"])
        except Exception:
            pass

    settings = getattr(c, "settings", None)
    default_chat_mdl = str(getattr(settings, "default_chat_model", "") or "gpt-6.1-terra")
    configured_mdl = str(db_chat.get("model_override") or "").strip()
    chat_effort_override = str(
        db_chat.get("reasoning_effort")
        or db_chat.get("reasoning_effort_override")
        or (c.chat or {}).get("reasoning_effort")
        or (c.chat or {}).get("reasoning_effort_override")
        or ""
    ).strip()
    configured_effort = chat_effort_override or str(getattr(settings, "default_reasoning_effort", "") or "auto")
    image_mdl = str(getattr(settings, "default_image_model", "") or "gpt-image-2.6")
    vdir_mdl = str(getattr(settings, "default_video_director_model", "") or "gpt-6.2-sol")
    if c.db is not None and hasattr(c.db, "get_setting"):
        try:
            if not configured_mdl:
                configured_mdl = str(await c.db.get_setting("chat_model", default_chat_mdl) or "").strip()
            if not chat_effort_override:
                eff_db = str(await c.db.get_setting("reasoning_effort", configured_effort) or "").strip()
                if eff_db:
                    configured_effort = eff_db
            img_db = str(await c.db.get_setting("image_model", image_mdl) or "").strip()
            if img_db:
                image_mdl = img_db
            vd_db = str(await c.db.get_setting("video_director_model", vdir_mdl) or "").strip()
            if vd_db:
                vdir_mdl = vd_db
        except Exception:
            pass
    configured_mdl = configured_mdl or default_chat_mdl

    last_actual = ""
    ro = getattr(c.db, "ro_conn", None) or getattr(c.db, "conn", None) if c.db is not None else None
    if ro is not None:
        try:
            cur = await ro.execute(
                "SELECT model FROM model_usage_log WHERE chat_id=? AND subsystem='main_llm' AND ok=1 AND model!='' ORDER BY id DESC LIMIT 1",
                (cid,),
            )
            row = await cur.fetchone()
            if row and row[0]:
                last_actual = str(row[0])
        except Exception:
            pass

    available: dict[str, dict[str, Any]] = {}
    llm = getattr(c, "llm", None)
    if llm is not None:
        probe_models = list(dict.fromkeys(m for m in (configured_mdl, last_actual, image_mdl, vdir_mdl) if m))
        for mspec in probe_models:
            rem = 0.0
            degraded = False
            try:
                if hasattr(llm, "_cooldown_remaining"):
                    rem = float(llm._cooldown_remaining(mspec) or 0.0)
                if hasattr(llm, "is_custom_model_degraded"):
                    degraded = bool(llm.is_custom_model_degraded(mspec))
            except Exception:
                pass
            if rem > 0.0:
                available[mspec] = {"status": "cooldown", "cooldown_sec": int(round(rem))}
            elif degraded:
                available[mspec] = {"status": "degraded", "cooldown_sec": 0}
            else:
                available[mspec] = {"status": "ready", "cooldown_sec": 0}

    bg_list: list[dict[str, Any]] = []
    bg_mgr = getattr(c, "bg_tasks", None)
    if bg_mgr is not None:
        raw_jobs = getattr(bg_mgr, "_jobs", None)
        if raw_jobs is None:
            raw_jobs = getattr(bg_mgr, "jobs", None)
        job_iter = list(raw_jobs.values()) if isinstance(raw_jobs, dict) else list(raw_jobs or ())
        for job in job_iter:
            if int(getattr(job, "chat_id", 0) or 0) == cid and str(getattr(job, "status", "")) not in ("done", "cancelled", "failed", "timeout"):
                bg_list.append({
                    "job_id": str(getattr(job, "job_id", "")),
                    "status": str(getattr(job, "status", "")),
                    "focus": str(getattr(job, "focus", "")),
                    "current_tool": str(getattr(job, "current_tool", "")),
                })

    art_list: list[dict[str, Any]] = []
    art_mgr = getattr(c, "art", None)
    if art_mgr is not None:
        for aj in list(getattr(art_mgr, "jobs", None) or ()):
            if int(getattr(aj, "chat_id", 0) or 0) == cid and str(getattr(aj, "status", "")) not in ("done", "cancelled", "failed", "error", "interrupted"):
                art_list.append({
                    "job_id": str(getattr(aj, "job_id", "")),
                    "status": str(getattr(aj, "status", "")),
                })

    quota_block: dict[str, Any] = {}
    if c.quotas is not None and hasattr(c.quotas, "evaluate_quota"):
        try:
            snap = await c.quotas.evaluate_quota(cid, int(c.sender_id or 0), is_dm=is_dm)
            quota_block = snap.to_public_dict(hide_owner=(not is_dm))
        except Exception:
            quota_block = {}

    payload = {
        "chat_id": cid,
        "chat_type": "dm" if is_dm else "group",
        "persona": {"id": persona_id, "name": persona_name},
        "models": {
            "configured": configured_mdl,
            "last_actual": last_actual,
            "reasoning_effort": configured_effort,
            "vision_native": bool(getattr(c, "native_vision_active", False)),
            "image_model": image_mdl,
            "video_director_model": vdir_mdl,
            "available": available,
        },
        "capabilities": {
            "enabled": bool(db_chat.get("enabled", 1)),
            "allow_art": bool(db_chat.get("allow_art", 1)),
            "allow_voice": bool(db_chat.get("allow_voice", 1)),
            "allow_music": bool(db_chat.get("allow_music", 1)),
            "allow_stickers": bool(db_chat.get("allow_stickers", 1)),
            "allow_reactions": bool(db_chat.get("allow_reactions", 1)),
            "allow_nsfw": bool(db_chat.get("allow_nsfw", 0)),
            "allow_proactive": bool(db_chat.get("allow_proactive", 1)),
            "allow_spontaneous": bool(db_chat.get("allow_spontaneous", 1)),
        },
        "active_ops": {
            "background_tasks_count": len(bg_list),
            "background_tasks": bg_list[:10],
            "art_jobs_count": len(art_list),
            "art_jobs": art_list[:10],
        },
        "quota": quota_block,
    }
    return json.dumps(payload, ensure_ascii=False)


async def exec_chat_info(
    executor: Any,
    *,
    action: str = "info",
    chat_query: str = "",
    query: str = "",
    limit: int | None = None,
    cursor: str = "",
) -> str:
    c = executor.ctx
    act = str(action or "info").strip().lower()
    if act == "self":
        return await _exec_self_state(executor)
    if act == "avatars":
        from ..avatar_catalog import AvatarUnavailable, catalog_for
        from ..multimodal_turn import native, observe
        if chat_query and str(chat_query) != str(c.chat_id):
            return json.dumps({"error": "avatar_scope_mismatch"})
        try:
            page, raw = await catalog_for(executor).page(query or "sender", limit or 12, cursor, sheet=True)
        except AvatarUnavailable as exc:
            return json.dumps(exc.fact)
        if raw:
            if native(c):
                page["sheet"] = await observe(c, raw, f"avatar:{page['subject_user_id']}/all",
                                              label=", ".join(item["ref"] for item in page["items"]))
            elif c.llm is not None:
                from ..image_utils import _sniff_raw_image_mime
                page["summary"] = await c.llm.vision_describe(
                    raw, mime_type=_sniff_raw_image_mime(raw), allow_nsfw=bool((c.chat or {}).get("allow_nsfw")),
                    prompt="Содержимое аватаров по номерам на листе.")
        return json.dumps(page, ensure_ascii=False)
    limit = limit or 100
    if act in ("commands", "capabilities", "help", "guide"):
        from ..commands import render_commands_for_agent
        return render_commands_for_agent(c.chat, is_owner=bool(c.is_owner), is_dm=(int(c.chat_id) > 0))
    if act in ("my_chats", "chats", "groups", "list"):
        include_dms = bool(c.is_owner)
        rows = await _collect_my_chats(executor, include_dms=include_dms, query=query, limit=limit)
        if not rows:
            return "Не нашёл чатов/групп по запросу." if query else "Список чатов пуст."
        scope = "все диалоги (включая ЛС — режим владельца)" if include_dms else "группы, супергруппы и каналы (личные ЛС скрыты)"
        lines = [f"Чаты и группы, где состоит Славик ({len(rows)} шт., {scope}):"]
        for r in rows:
            cur_mark = " [ТЕКУЩИЙ]" if r["chat_id"] == int(c.chat_id) else ""
            un_s = f" @{r['username']}" if r.get("username") else ""
            pc_s = f", участников: {r['participants_count']}" if r.get("participants_count") is not None else ""
            en_s = "вкл" if r.get("enabled") else "выкл"
            lines.append(f"• «{r['title']}»{un_s} | id={r['chat_id']} | {r['chat_type']}{pc_s} | {en_s}{cur_mark}")
        return "\n".join(lines)

    target_cid, meta_hint, err = await _resolve_target_chat(executor, chat_query)
    if err or target_cid is None:
        return err or "Ошибка: чат не найден."

    if act in ("members", "participants", "roster"):
        return await _exec_members(executor, target_cid, query=query, limit=limit, admins_only=False)
    if act in ("admins", "moderators"):
        return await _exec_members(executor, target_cid, query=query, limit=min(100, int(limit or 50)), admins_only=True)
    if act in ("user", "profile", "member"):
        return await _exec_user_profile(executor, target_cid, target=query or "sender")
    return await _exec_chat_summary(executor, target_cid, meta_hint)
