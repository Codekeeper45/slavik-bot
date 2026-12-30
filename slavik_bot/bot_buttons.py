"""Telegram bot button inspection & interaction (inline callback buttons + reply keyboards).

Allows Slavik to:
1. See inline buttons (`ReplyInlineMarkup`) and reply keyboards (`ReplyKeyboardMarkup`) attached to bot
   messages (Iris, Mafia/game bots, menus, quizzes, etc.) inside chat history & reply context.
2. Click callback buttons (`m.click(row, col)`) or send reply-keyboard choices safely, read callback
   toast/alert answers, and immediately observe edited message state / newly appeared buttons & bot replies.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any, Optional, Sequence

from .forum_delivery import send_in_topic

log = logging.getLogger("slavik.bot_buttons")

TOOL_NAME = "click_bot_button"

TOOL_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": TOOL_NAME,
        "description": (
            "КОГДА: нажать inline-кнопку или кнопку клавиатуры у сообщения бота в этом чате (например Ирис: дуэль/рулетка/меню, игровые боты, голосовалки) "
            "или посмотреть актуальные кнопки (если вызвать без button_text/row/col). Возвращает ответ кнопки (alert/toast), обновлённый текст и новые кнопки."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "message_id": {
                    "type": "integer",
                    "description": "ID сообщения бота (#msg_id). Если 0 — берётся последнее сообщение с кнопками в чате.",
                },
                "button_text": {
                    "type": "string",
                    "description": "Текст нужной кнопки (можно без эмодзи, напр. 'Принять' или 'Выстрел'). Пусто при row/col < 0 = показать актуальные кнопки.",
                },
                "row": {
                    "type": "integer",
                    "description": "Индекс строки кнопки с 0 (альтернатива button_text, из [r,c]).",
                    "default": -1,
                },
                "col": {
                    "type": "integer",
                    "description": "Индекс столбца кнопки с 0 (вместе с row, из [r,c]).",
                    "default": -1,
                },
            },
            "required": [],
        },
    },
}

_BUTTON_TRIGGER_HINT_RE = re.compile(
    r"\b(?:кнопк\w*|нажм\w*|нажат\w*|жми\w*|клик\w*|тыкн\w*|тапн\w*|ирис\w*|iris|дуэл\w*|рулетк\w*|меню|button|click|inline)\b",
    re.I,
)
_ALPHA_RE = re.compile(r"[a-zа-яё0-9]+", re.I)


def _norm_alpha(s: str) -> str:
    return " ".join(_ALPHA_RE.findall(str(s or "").lower().replace("ё", "е")))


def extract_buttons_from_message(msg: Any) -> list[dict[str, Any]]:
    """Extract normalized button descriptors from a Telethon Message's `reply_markup`."""
    if msg is None:
        return []
    markup = getattr(msg, "reply_markup", None)
    if markup is None:
        return []
    rows = getattr(markup, "rows", None)
    if not rows:
        return []
    m_cls = type(markup).__name__
    is_reply_kb = "ReplyKeyboard" in m_cls and "Inline" not in m_cls
    out: list[dict[str, Any]] = []
    for r_idx, row_obj in enumerate(rows):
        row_btns = getattr(row_obj, "buttons", None) or ()
        for c_idx, btn in enumerate(row_btns):
            if len(out) >= 100:
                return out
            b_cls = type(btn).__name__
            txt = re.sub(r"\s+", " ", str(getattr(btn, "text", "") or "")).strip()[:64]
            if not txt:
                continue
            item: dict[str, Any] = {"r": int(r_idx), "c": int(c_idx), "text": txt}
            if is_reply_kb:
                if any(k in b_cls for k in ("RequestPhone", "RequestGeo", "RequestPeer", "RequestPoll")):
                    item["kind"] = "restricted"
                else:
                    item["kind"] = "reply"
            else:
                if "Callback" in b_cls or getattr(btn, "data", None) is not None:
                    item["kind"] = "callback"
                elif "Url" in b_cls or (getattr(btn, "url", None) and "WebView" not in b_cls):
                    item["kind"] = "url"
                    item["url"] = str(getattr(btn, "url", "") or "")[:220]
                elif "WebView" in b_cls:
                    item["kind"] = "webview"
                    u_wv = str(getattr(btn, "url", "") or "")[:220]
                    if u_wv:
                        item["url"] = u_wv
                elif "SwitchInline" in b_cls:
                    item["kind"] = "switch_inline"
                    q_si = str(getattr(btn, "query", "") or "")[:80]
                    if q_si:
                        item["query"] = q_si
                elif "Copy" in b_cls:
                    item["kind"] = "copy"
                    ct = str(getattr(btn, "copy_text", "") or "")[:120]
                    if ct:
                        item["copy_text"] = ct
                elif "Game" in b_cls:
                    item["kind"] = "game"
                elif "Buy" in b_cls:
                    item["kind"] = "buy"
                else:
                    item["kind"] = "other"
            out.append(item)
    return out


def serialize_buttons_json(buttons: Sequence[dict[str, Any]]) -> str:
    if not buttons:
        return ""
    try:
        return json.dumps(list(buttons)[:100], ensure_ascii=False, separators=(",", ":"))
    except Exception:
        return ""


def parse_buttons_json(raw: Any) -> list[dict[str, Any]]:
    if not raw:
        return []
    if isinstance(raw, list):
        return [b for b in raw if isinstance(b, dict) and b.get("text")]
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return []
        try:
            obj = json.loads(s)
            if isinstance(obj, list):
                return [b for b in obj if isinstance(b, dict) and b.get("text")]
        except Exception:
            return []
    return []


def format_buttons_tag(raw: Any, *, max_chars: int = 420) -> str:
    """Render buttons compactly for LLM chat context:
    `[кнопки: [0,0] «✅ Принять» | [0,1] «❌ Отказаться»]`."""
    btns = parse_buttons_json(raw)
    if not btns:
        return ""
    all_reply = all(str(b.get("kind") or "") in ("reply", "restricted") for b in btns)
    label = "клавиатура" if all_reply else "кнопки"
    pieces: list[str] = []
    cur_len = len(label) + 5
    for idx, b in enumerate(btns):
        txt = str(b.get("text") or "").strip()[:48]
        r_i, c_i = int(b.get("r", 0)), int(b.get("c", 0))
        kind = str(b.get("kind") or "callback")
        extra = ""
        if kind == "url" and b.get("url"):
            extra = f" (url: {str(b['url'])[:80]})"
        elif kind == "webview":
            extra = " (mini-app)"
        elif kind == "buy":
            extra = " (оплата)"
        elif kind == "restricted":
            extra = " (контакт/гео)"
        bit = f"[{r_i},{c_i}] «{txt}»{extra}"
        if cur_len + len(bit) + 3 > max_chars and pieces:
            rem = len(btns) - idx
            pieces.append(f"…(+{rem})")
            break
        pieces.append(bit)
        cur_len += len(bit) + 3
    return f"[{label}: {' | '.join(pieces)}]" if pieces else ""


def should_offer_bot_button_tool(
    recent_msgs: Sequence[dict[str, Any]],
    *,
    reply_block: str = "",
    trigger_text: str = "",
) -> bool:
    """Dynamically expose `click_bot_button` in turns where bot buttons are present or relevant."""
    if _BUTTON_TRIGGER_HINT_RE.search(trigger_text or ""):
        return True
    rb = reply_block or ""
    if "[кнопки:" in rb or "[клавиатура:" in rb or "[бот]" in rb or " бот:" in rb.lower() or "bot)" in rb.lower():
        return True
    for m in list(recent_msgs or ())[-25:]:
        if str(m.get("buttons_json") or "").strip():
            return True
        sn = str(m.get("sender_name") or "")
        su = str(m.get("sender_username") or "").lower()
        if "[бот]" in sn or (su.endswith("bot") and not m.get("is_bot")):
            return True
    return False


def _match_button(
    btns: list[dict[str, Any]],
    *,
    button_text: str = "",
    row: int = -1,
    col: int = -1,
) -> Optional[dict[str, Any]]:
    if int(row) >= 0 and int(col) >= 0:
        for b in btns:
            if int(b.get("r", -1)) == int(row) and int(b.get("c", -1)) == int(col):
                return b
        return None
    q_raw = str(button_text or "").strip()
    if not q_raw:
        return None
    q_low = re.sub(r"\s+", " ", q_raw).lower()
    # 1. Exact case-insensitive match
    for b in btns:
        if re.sub(r"\s+", " ", str(b.get("text") or "")).strip().lower() == q_low:
            return b
    # 2. Exact alphanumeric match (ignores emojis & punctuation, e.g. "Принять" -> "✅ Принять")
    q_al = _norm_alpha(q_raw)
    if q_al:
        for b in btns:
            if _norm_alpha(str(b.get("text") or "")) == q_al:
                return b
        # 3. Safe unambiguous substring match on normalized text (never match tiny "Да" inside "Удар" or "1" inside "10"!)
        fuzzy_hits: list[dict[str, Any]] = []
        for b in btns:
            b_al = _norm_alpha(str(b.get("text") or ""))
            if not b_al:
                continue
            fwd_ok = (len(q_al) >= 2 and q_al in b_al) or bool(re.search(rf"(?<!\w){re.escape(q_al)}(?!\w)", b_al))
            rev_ok = len(b_al) >= 4 and bool(re.search(rf"(?<!\w){re.escape(b_al)}(?!\w)", q_al))
            if fwd_ok or rev_ok:
                fuzzy_hits.append(b)
        if len(fuzzy_hits) == 1:
            return fuzzy_hits[0]
        if len(fuzzy_hits) > 1:
            return None
    # 4. Raw substring fallback (for emoji-only buttons like "👍" / "🔫")
    raw_hits = [b for b in btns if q_low in str(b.get("text") or "").lower()]
    if len(raw_hits) == 1:
        return raw_hits[0]
    return None


def _msg_matches_thread(msg: Any, thread_id: int) -> bool:
    if int(thread_id or 0) <= 0:
        return True
    rep = getattr(msg, "reply_to", None)
    if rep is None:
        return int(getattr(msg, "id", 0) or 0) == int(thread_id)
    top_id = int(getattr(rep, "reply_to_top_id", 0) or 0)
    r_mid = int(getattr(rep, "reply_to_msg_id", 0) or 0)
    if top_id > 0:
        return top_id == int(thread_id)
    if bool(getattr(rep, "forum_topic", False)) and r_mid > 0:
        return r_mid == int(thread_id)
    return True


async def click_message_button(
    ctx: Any,
    *,
    message_id: int = 0,
    button_text: str = "",
    row: int = -1,
    col: int = -1,
) -> str:
    """Inspect or click a Telegram bot button (inline callback or reply keyboard) on `#message_id`."""
    client = getattr(ctx, "client", None)
    if client is None:
        return "Telegram-клиент недоступен."
    chat_id = int(ctx.chat_id)
    mid = int(message_id or 0)
    target_msg: Any = None

    if mid > 0:
        try:
            got = await client.get_messages(chat_id, ids=mid)
            target_msg = got[0] if isinstance(got, list) and got else got
        except Exception as e:
            return f"Не удалось загрузить сообщение #{mid}: {e}"
    else:
        # Auto-pick triggering bot msg first, then reply target, else scan latest messages in the same forum topic
        cand_ids: list[int] = []
        for _cid_attr in ("msg_id", "reply_to_id"):
            _cv = int(getattr(ctx, _cid_attr, 0) or 0)
            if _cv > 0 and _cv not in cand_ids:
                cand_ids.append(_cv)
        for cid_m in cand_ids:
            try:
                gm = await client.get_messages(chat_id, ids=cid_m)
                gm_one = gm[0] if isinstance(gm, list) and gm else gm
                if gm_one is not None and extract_buttons_from_message(gm_one):
                    target_msg = gm_one
                    mid = int(getattr(gm_one, "id", cid_m) or cid_m)
                    break
            except Exception:
                pass
        if target_msg is None:
            ctx_tid = int(getattr(ctx, "thread_id", 0) or 0)
            try:
                if ctx_tid > 0:
                    try:
                        recent_tg = await client.get_messages(chat_id, limit=12, reply_to=ctx_tid)
                    except TypeError:
                        recent_tg = await client.get_messages(chat_id, limit=12)
                else:
                    recent_tg = await client.get_messages(chat_id, limit=12)
                for rm in (recent_tg or ()):
                    if not _msg_matches_thread(rm, ctx_tid):
                        continue
                    if extract_buttons_from_message(rm):
                        target_msg = rm
                        mid = int(getattr(rm, "id", 0) or 0)
                        break
            except Exception as e:
                return f"Не удалось просканировать сообщения с кнопками: {e}"

    if target_msg is None or mid <= 0:
        return "В последних сообщениях чата не найдено сообщение с кнопками."

    if hasattr(ctx, "verified_msg_ids"):
        ctx.verified_msg_ids.add(mid)
    btns = extract_buttons_from_message(target_msg)
    btns_json = serialize_buttons_json(btns)
    if getattr(ctx, "db", None) is not None and hasattr(ctx.db, "update_message_buttons"):
        try:
            await ctx.db.update_message_buttons(chat_id, mid, btns_json)
        except Exception:
            pass

    if not btns:
        return f"У сообщения #{mid} сейчас нет активных кнопок (возможно, бот уже убрал клавиатуру)."

    # List-only mode when caller didn't specify which button to click
    if not str(button_text or "").strip() and int(row) < 0 and int(col) < 0:
        txt_snip = re.sub(r"\s+", " ", str(getattr(target_msg, "raw_text", "") or "")).strip()[:240]
        return f"Сообщение #{mid}: «{txt_snip}»\n{format_buttons_tag(btns, max_chars=900)}"

    chosen = _match_button(btns, button_text=button_text, row=row, col=col)
    if chosen is None:
        return (
            f"Кнопка {button_text!r} (row={row}, col={col}) не найдена на #{mid}.\n"
            f"Актуальные кнопки: {format_buttons_tag(btns, max_chars=900)}"
        )

    kind = str(chosen.get("kind") or "callback")
    b_txt = str(chosen.get("text") or "")
    r_i, c_i = int(chosen["r"]), int(chosen["c"])

    if kind in ("url", "webview"):
        u = str(chosen.get("url") or "")
        return (
            f"Кнопка [{r_i},{c_i}] «{b_txt}» на #{mid} — это ссылка ({kind}): {u or '(URL скрыт)'}. "
            "Callback не отправляется; если нужно изучить страницу, используй fetch_url/web_digest_link."
        )
    if kind == "copy":
        return f"Кнопка [{r_i},{c_i}] «{b_txt}» на #{mid} копирует текст: «{chosen.get('copy_text', '')}»."
    if kind == "switch_inline":
        return f"Кнопка [{r_i},{c_i}] «{b_txt}» на #{mid} — inline-запрос (query={chosen.get('query', '')!r}), не callback."
    if kind in ("buy", "restricted"):
        return f"Кнопка [{r_i},{c_i}] «{b_txt}» на #{mid} запрашивает оплату/телефон/геолокацию — нажимать её небезопасно."

    old_txt = str(getattr(target_msg, "raw_text", "") or "")
    sender_obj = getattr(ctx, "sender", None)
    ctx_tid = int(getattr(ctx, "thread_id", 0) or 0)
    bot_sid = int(getattr(target_msg, "sender_id", 0) or 0)
    allow_links = bool((getattr(ctx, "chat", None) or {}).get("allow_tg_links", 1))
    # Capture latest chat msg_id BEFORE clicking so clicking an older bot msg never pulls stale history as "new replies"
    baseline_mid = max(mid, int(getattr(ctx, "msg_id", 0) or 0))
    if getattr(ctx, "db", None) is not None and hasattr(ctx.db, "get_recent_messages"):
        try:
            _rec_b = await ctx.db.get_recent_messages(chat_id, limit=1, thread_id=(ctx_tid or None))
            if _rec_b:
                baseline_mid = max(baseline_mid, int(_rec_b[-1].get("msg_id") or 0))
        except Exception:
            pass

    if kind == "reply":
        # ReplyKeyboardMarkup button -> send button's text as a normal reply to the bot message
        if sender_obj is not None and hasattr(sender_obj, "send_burst"):
            s_ids = await sender_obj.send_burst(
                client, chat_id, b_txt, reply_to=mid, burst_enabled=False, max_burst=1,
                thread_id=ctx_tid, allow_tg_links=allow_links,
            )
            sent_id = int(s_ids[0]) if s_ids else 0
        else:
            sm = await send_in_topic(client.send_message, chat_id, b_txt, thread_id=ctx_tid, reply_to=mid)
            sent_id = int(getattr(sm, "id", 0) or 0)
        if sent_id and getattr(ctx, "db", None) is not None:
            try:
                await ctx.db.save_message(
                    chat_id=chat_id,
                    msg_id=int(sent_id),
                    sender_id=int(getattr(ctx, "bot_id", 0) or 0),
                    sender_name=str(getattr(getattr(ctx, "settings", None), "bot_name", "Славик") or "Славик"),
                    sender_username="",
                    reply_to_msg_id=mid,
                    text=b_txt,
                    is_bot=True,
                    thread_id=ctx_tid,
                )
            except Exception:
                pass
        if hasattr(ctx, "sent_texts_in_turn"):
            ctx.sent_texts_in_turn.append(b_txt)
        if sent_id:
            if hasattr(ctx, "sent_msg_ids_in_turn"):
                ctx.sent_msg_ids_in_turn.append(int(sent_id))
            elif hasattr(ctx, "sent_msg_ids"):
                ctx.sent_msg_ids.append(int(sent_id))
        if hasattr(ctx, "clicked_bot_button_in_turn"):
            ctx.clicked_bot_button_in_turn = True
        await asyncio.sleep(1.0)
        new_replies = await _fetch_followup_bot_messages(
            client, chat_id, after_msg_id=max(baseline_mid, int(sent_id or mid)),
            db=getattr(ctx, "db", None), bot_sender_id=bot_sid, thread_id=ctx_tid,
        )
        out_parts = [f"Нажал кнопку клавиатуры [{r_i},{c_i}] «{b_txt}» (отправлено #{sent_id or 0} в ответ на #{mid})."]
        if new_replies:
            out_parts.append("Ответ бота:\n" + "\n".join(line for _, line in new_replies))
        return "\n".join(out_parts)

    # Inline callback / game button click via Telethon `msg.click(row, col)`
    cb_ans: Any = None
    click_err = ""
    try:
        if sender_obj is not None and hasattr(sender_obj, "run_action_safe"):
            cb_ans = await asyncio.wait_for(
                sender_obj.run_action_safe(chat_id, lambda: target_msg.click(r_i, c_i), remember_own=False),
                timeout=12.0,
            )
        else:
            cb_ans = await asyncio.wait_for(target_msg.click(r_i, c_i), timeout=12.0)
    except asyncio.TimeoutError:
        click_err = "бот не ответил на callback за 12с (таймаут)"
    except Exception as e:
        click_err = f"{type(e).__name__}: {str(e)[:180]}"

    if click_err:
        return (
            f"Ошибка при нажатии кнопки [{r_i},{c_i}] «{b_txt}» на #{mid}: {click_err}. "
            f"Кнопки на момент клика: {format_buttons_tag(btns, max_chars=500)}"
        )

    if hasattr(ctx, "clicked_bot_button_in_turn"):
        ctx.clicked_bot_button_in_turn = True
    out_lines = [f"Нажал кнопку [{r_i},{c_i}] «{b_txt}» на сообщении #{mid}."]
    cb_msg = str(getattr(cb_ans, "message", "") or "").strip() if cb_ans is not None else ""
    cb_alert = bool(getattr(cb_ans, "alert", False)) if cb_ans is not None else False
    cb_url = str(getattr(cb_ans, "url", "") or "").strip() if cb_ans is not None else ""
    if cb_msg:
        out_lines.append(f"{'Окно-уведомление (alert)' if cb_alert else 'Ответ кнопки (toast)'}: «{cb_msg[:350]}»")
    if cb_url:
        out_lines.append(f"Кнопка вернула URL: {cb_url[:220]}")

    # Give the remote bot ~0.85s to edit the message or post a follow-up message in chat
    await asyncio.sleep(0.85)
    try:
        after_raw = await client.get_messages(chat_id, ids=mid)
        m_after = after_raw[0] if isinstance(after_raw, list) and after_raw else after_raw
        if m_after is not None:
            new_txt = str(getattr(m_after, "raw_text", "") or "")
            new_btns = extract_buttons_from_message(m_after)
            new_bjson = serialize_buttons_json(new_btns)
            if getattr(ctx, "db", None) is not None:
                try:
                    if hasattr(ctx.db, "update_message_text"):
                        stamp = getattr(m_after, "edit_date", None)
                        await ctx.db.update_message_text(
                            chat_id, mid, new_txt, buttons_json=new_bjson,
                            edit_ts=stamp.timestamp() if stamp else None,
                        )
                except Exception:
                    pass
            if new_txt.strip() != old_txt.strip():
                out_lines.append(f"Сообщение #{mid} обновилось:\n{new_txt[:700]}")
            if new_bjson != btns_json:
                out_lines.append(
                    f"Новые кнопки на #{mid}: {format_buttons_tag(new_btns, max_chars=700) or '(кнопки убраны)'}"
                )
    except Exception as e:
        log.debug("Post-click refresh on #%s failed: %s", mid, e)

    new_replies = await _fetch_followup_bot_messages(
        client, chat_id, after_msg_id=baseline_mid, db=getattr(ctx, "db", None),
        bot_sender_id=bot_sid, thread_id=ctx_tid,
    )
    if new_replies:
        if hasattr(ctx, "verified_msg_ids"):
            for nr_mid, _ in new_replies:
                if nr_mid > 0:
                    ctx.verified_msg_ids.add(nr_mid)
        out_lines.append("Новые сообщения бота после нажатия:\n" + "\n".join(line for _, line in new_replies))
    return "\n".join(out_lines)


async def _fetch_followup_bot_messages(
    client: Any,
    chat_id: int,
    *,
    after_msg_id: int,
    db: Any = None,
    bot_sender_id: int = 0,
    thread_id: int = 0,
) -> list[tuple[int, str]]:
    """Fetch up to 3 newly arrived bot messages posted right after clicking a button (forum-topic isolated)."""
    out: list[tuple[int, str]] = []
    try:
        if int(thread_id or 0) > 0:
            try:
                latest = await client.get_messages(chat_id, limit=6, reply_to=int(thread_id))
            except TypeError:
                latest = await client.get_messages(chat_id, limit=6)
        else:
            latest = await client.get_messages(chat_id, limit=5)
        for lm in reversed(list(latest or ())):
            if not _msg_matches_thread(lm, int(thread_id or 0)):
                continue
            lmid = int(getattr(lm, "id", 0) or 0)
            if lmid <= int(after_msg_id or 0):
                continue
            lsid = int(getattr(lm, "sender_id", 0) or 0)
            lsnd = getattr(lm, "sender", None)
            is_b = bool(getattr(lsnd, "bot", False)) or (bot_sender_id and lsid == bot_sender_id)
            if not is_b:
                continue
            ltxt = re.sub(r"\s+", " ", str(getattr(lm, "raw_text", "") or "")).strip()[:360]
            lbtns = extract_buttons_from_message(lm)
            ltag = format_buttons_tag(lbtns, max_chars=420)
            if db is not None and lbtns and hasattr(db, "update_message_buttons"):
                try:
                    await db.update_message_buttons(chat_id, lmid, serialize_buttons_json(lbtns))
                except Exception:
                    pass
            line = f"• #{lmid}: {ltxt}" + (f" {ltag}" if ltag else "")
            out.append((lmid, line.strip()))
            if len(out) >= 3:
                break
    except Exception:
        pass
    return out
