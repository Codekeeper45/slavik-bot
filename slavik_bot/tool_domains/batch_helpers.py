"""v9.6 Batch Tool Helpers:
  - build_labeled_contact_sheet(): merges 2..24 images into 1 crisp numbered PIL sheet for 1-call Vision inspection
  - resolve_lyrics_for_voice(): server-side lyrics resolver for `send_voice(lyrics_query=...)` so OpenAI-family
    models (gpt-6.1-terra) never hit output-token copyright refusal when asked to sing a real song!
"""
from __future__ import annotations

import io
import json
import logging
import math
import re
from pathlib import Path
from typing import Any, Optional, Sequence

from PIL import Image, ImageDraw, ImageFont

log = logging.getLogger("slavik.batch_helpers")

_CACHED_FONT_PATH: Optional[str] = None
_FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/dejavu-sans-fonts/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/liberation-sans-fonts/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
    "/usr/share/fonts/google-noto/NotoSans-Bold.ttf",
    "/usr/share/fonts/gnu-free/FreeSansBold.ttf",
)


def _load_bold_font(size: int) -> Any:
    """Load a Cyrillic-capable TrueType bold font across Debian/Ubuntu, Fedora/RHEL, Arch, and Alpine."""
    global _CACHED_FONT_PATH
    if _CACHED_FONT_PATH is None:
        found = ""
        for p_str in _FONT_CANDIDATES:
            if Path(p_str).is_file():
                found = p_str
                break
        if not found:
            fonts_root = Path("/usr/share/fonts")
            if fonts_root.is_dir():
                for pat in ("*DejaVuSans*Bold*.ttf", "*LiberationSans*Bold*.ttf", "*NotoSans*Bold*.ttf", "*DejaVuSans.ttf"):
                    hit = next(fonts_root.rglob(pat), None)
                    if hit and hit.is_file():
                        found = str(hit)
                        break
        _CACHED_FONT_PATH = found
    if _CACHED_FONT_PATH:
        try:
            return ImageFont.truetype(_CACHED_FONT_PATH, size)
        except Exception:
            pass
    return ImageFont.load_default()


def build_labeled_contact_sheet(
    labeled_images: Sequence[tuple[str, bytes]],
    *,
    cell_size: tuple[int, int] = (460, 460),
    max_cols: int = 3,
) -> Optional[bytes]:
    """Compose 2..24 labeled images into a single clean JPEG contact sheet (~35ms) for 1-shot VLM inspection."""
    items = [(str(lbl), raw) for lbl, raw in labeled_images if raw]
    if len(items) > 6:
        from ..reference_boards import contact_sheet
        return contact_sheet([raw for _, raw in items], ids=[label for label, _ in items])[0]
    if not items:
        return None
    n = len(items)
    cols = min(max_cols, n)
    rows = math.ceil(n / cols)
    cw, ch = (720, 720) if (cell_size == (460, 460) and n <= 3) else cell_size
    banner_h = 34
    pad = 10
    total_w = cols * cw + (cols + 1) * pad
    total_h = rows * (ch + banner_h) + (rows + 1) * pad

    sheet = Image.new("RGB", (total_w, total_h), (18, 20, 26))
    draw = ImageDraw.Draw(sheet)
    font = _load_bold_font(18)

    placed = 0
    for idx, (lbl, raw) in enumerate(items):
        r = idx // cols
        c = idx % cols
        x0 = pad + c * (cw + pad)
        y0 = pad + r * (ch + banner_h + pad)
        # Draw high-contrast label bar
        draw.rectangle([x0, y0, x0 + cw, y0 + banner_h], fill=(38, 44, 58))
        draw.text((x0 + 8, y0 + 7), lbl[:44], fill=(245, 248, 255), font=font)
        try:
            with Image.open(io.BytesIO(raw)) as im:
                if im.mode in ("RGBA", "LA", "P"):
                    bg = Image.new("RGB", im.size, (28, 30, 38))
                    rgba = im.convert("RGBA")
                    bg.paste(rgba, mask=rgba.split()[-1])
                    im_rgb = bg
                else:
                    im_rgb = im.convert("RGB")
                im_rgb.thumbnail((cw, ch), Image.Resampling.LANCZOS)
                ox = x0 + (cw - im_rgb.width) // 2
                oy = y0 + banner_h + (ch - im_rgb.height) // 2
                sheet.paste(im_rgb, (ox, oy))
                placed += 1
        except Exception as e:
            draw.text((x0 + 12, y0 + banner_h + 20), f"[decode err: {str(e)[:30]}]", fill=(255, 110, 110), font=font)

    if placed == 0:
        return None
    buf = io.BytesIO()
    sheet.save(buf, format="JPEG", quality=86, optimize=True)
    return buf.getvalue()


_LYRICS_NOISE_LINE_RE = re.compile(
    r"^(?:http|www\.|©|copyright|embed|you might also like|see .* live|get tickets|"
    r"home|search|sign\s+in|log\s+in|register|menu|alphabet|artists?|albums?|charts?|top\s+\d+|"
    r"privacy\s+policy|terms\s+of|cookies?|contact\s+us|about\s+us|skip\s+to|"
    r"главная|поиск|исполнител|альбом|новинки|рейтинг|войти|регистрация|правообладател|обратная\s+связь|"
    r"перевод(?:\s+песни)?|текст\s+и\s+перевод|добавить\s+текст|комментарии|читать\s+далее|смотреть\s+клип|"
    r"аккорды|похожие\s+песни|подписаться|поделиться|слушать|скачать|текст\s+песни|lyrics\s*$)",
    re.I,
)
_LYRICS_SECTION_HDR_RE = re.compile(
    r"^(?:\[?(?:verse|chorus|куплет|припев|бридж|интро|аутро|outro|intro|bridge|pre-chorus)[^\]]*\]?:?|"
    r"текст\s+песни\b.*|lyrics\b.*)$",
    re.I,
)
_LYRICS_MARKDOWN_OR_URL_RE = re.compile(
    r"\]\s*\(|!\[|https?://|www\.|<[a-z/][^>]*>|/[a-z0-9_.-]+/[a-z0-9_.-]+|\.(?:html?|php|aspx|jpg|png|webp|svg|css|js)\b",
    re.I,
)
_WORD_TOK_RE = re.compile(r"[^\W\d_]{2,}", re.UNICODE)
_CJK_CHAR_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]")


def _line_lyric_units(ln: str) -> tuple[int, int]:
    """Return `(word_units, letter_count)` supporting Latin, Cyrillic/Kazakh/Ukrainian, European, and CJK."""
    cjk_n = len(_CJK_CHAR_RE.findall(ln))
    words_n = len(_WORD_TOK_RE.findall(ln))
    alpha_n = sum(1 for ch in ln if ch.isalpha())
    if cjk_n >= 4:
        # Treat each ~2 CJK characters as 1 word unit for average length scoring
        return max(words_n, cjk_n // 2), max(alpha_n, cjk_n)
    return words_n, alpha_n


def _extract_clean_lyrics_scored(
    raw_pages: Sequence[str],
    *,
    song_query: str = "",
    max_chars: int = 420,
) -> tuple[str, float]:
    """Extract `(clean_lyrics_excerpt, score)` from raw lyrics markdown/HTML text.

    Strictly rejects Markdown links (`[A](/alphabet/litA)`), navigation menus, URLs, HTML tags,
    and 1-2 word link lists so TTS never sings website chrome.
    """
    q_words = {w.lower() for w in _WORD_TOK_RE.findall(song_query or "") if len(w) >= 3}
    best_block: list[str] = []
    best_score: float = -1e9

    def _score_block(blk: list[str], *, after_hdr: bool, page_has_q: bool) -> float:
        if len(blk) < 4:
            return -1e9
        unit_counts = [_line_lyric_units(ln)[0] for ln in blk]
        avg_w = sum(unit_counts) / float(len(blk))
        if avg_w < 2.6:
            return -1e9  # menus / artist lists / alphabet bars have ~1-2 words per line
        dash_lines = sum(1 for ln in blk if " - " in ln or " — " in ln)
        if dash_lines >= max(3, int(len(blk) * 0.55)):
            return -1e9  # "Artist - Track" sidebar list
        sc = 0.0
        if after_hdr:
            sc += 35.0
        if page_has_q:
            sc += 18.0
        sc += min(len(blk), 12) * 8.0
        sc += min(avg_w, 9.0) * 6.0
        sweet = sum(1 for ln in blk if 10 <= len(ln) <= 78)
        sc += sweet * 4.0
        # Penalize repetitive Title Case nav lists
        tc_lines = sum(1 for ln in blk if sum(1 for w in ln.split() if w[:1].isupper()) >= max(2, len(ln.split())))
        if tc_lines >= int(len(blk) * 0.75) and avg_w < 4.5:
            sc -= 40.0
        return sc

    def _flush(blk: list[str], after_h: bool, has_q: bool) -> None:
        nonlocal best_score, best_block
        if len(blk) >= 4:
            sc = _score_block(blk, after_hdr=after_h, page_has_q=has_q)
            if sc > best_score:
                best_score = sc
                best_block = list(blk)

    for page in raw_pages:
        if not page:
            continue
        page_low = page.lower()
        page_has_q = bool(q_words and sum(1 for w in q_words if w in page_low) >= min(2, len(q_words)))
        cur_block: list[str] = []
        cur_after_hdr = False
        pending_hdr = False
        for raw_ln in page.splitlines():
            s_raw = raw_ln.strip()
            if not s_raw:
                _flush(cur_block, cur_after_hdr, page_has_q)
                cur_block = []
                cur_after_hdr = False
                continue
            # Reject raw markdown links / images / HTML / URLs / path crumbs BEFORE stripping brackets!
            if (
                _LYRICS_MARKDOWN_OR_URL_RE.search(s_raw)
                or s_raw.startswith(("- [", "* [", "+ [", "• [", "|"))
                or s_raw.count("|") >= 2
                or s_raw.count(" / ") >= 2
                or "»" in s_raw
                or "›" in s_raw
            ):
                _flush(cur_block, cur_after_hdr, page_has_q)
                cur_block = []
                cur_after_hdr = False
                pending_hdr = False
                continue
            ln = re.sub(r"[#*_`>]+", "", s_raw).strip()
            if _LYRICS_SECTION_HDR_RE.match(ln):
                _flush(cur_block, cur_after_hdr, page_has_q)
                cur_block = []
                cur_after_hdr = False
                pending_hdr = True
                continue
            if (
                not ln
                or len(ln) > 105
                or "[" in ln
                or "]" in ln
                or "{" in ln
                or "}" in ln
                or _LYRICS_NOISE_LINE_RE.match(ln)
            ):
                _flush(cur_block, cur_after_hdr, page_has_q)
                cur_block = []
                cur_after_hdr = False
                pending_hdr = False
                continue
            w_cnt, a_cnt = _line_lyric_units(ln)
            # Allow a brief punchy line ("Let it be", "I'm a man", "Я не сплю") inside an active verse
            is_valid_line = (w_cnt >= 2 and a_cnt >= 6) or (bool(cur_block) and w_cnt >= 1 and a_cnt >= 4)
            if is_valid_line:
                if not cur_block and pending_hdr:
                    cur_after_hdr = True
                    pending_hdr = False
                cur_block.append(ln)
            else:
                _flush(cur_block, cur_after_hdr, page_has_q)
                cur_block = []
                cur_after_hdr = False
                pending_hdr = False
        _flush(cur_block, cur_after_hdr, page_has_q)

    if not best_block or best_score <= 0:
        return "", -1e9
    out_lines: list[str] = []
    total = 0
    for ln in best_block[:10]:
        if total + len(ln) + 2 > max_chars and len(out_lines) >= 4:
            break
        out_lines.append(ln)
        total += len(ln) + 2
    return "\n".join(out_lines), best_score


def _extract_clean_lyrics_excerpt(
    raw_pages: Sequence[str],
    *,
    song_query: str = "",
    max_chars: int = 420,
) -> str:
    """Extract a clean, singable 4-10 line verse/chorus excerpt from raw lyrics markdown/HTML text."""
    ex, _ = _extract_clean_lyrics_scored(raw_pages, song_query=song_query, max_chars=max_chars)
    return ex


async def resolve_lyrics_for_voice_detailed(
    executor: Any, song_query: str, *, max_chars: int = 420
) -> tuple[str, str]:
    """Server-side verified song lyrics lookup returning `(clean_lyrics, source_url)`.

    Fail-closed: returns `("", "")` rather than website menus/markdown links.
    Ranks candidate pages by lyrical block quality score (not raw string length!).
    """
    q = (song_query or "").strip()
    if not q:
        return "", ""
    search_q = f"{q} lyrics текст песни"
    try:
        from ..free_web_search import free_web_extract, free_web_search

        data = await free_web_search(search_q, topic="general", max_results=6, timeout=14.0)
        results = (data or {}).get("results") or []
        best_excerpt = ""
        best_url = ""
        best_key: tuple[float, int] = (-1e9, 0)
        urls_to_extract: list[str] = []
        for item in results:
            u = str(item.get("url") or "").strip()
            rc = str(item.get("raw_content") or "")
            snippet = str(item.get("content") or "")
            cand_pages = [p for p in (rc, snippet) if len(p) >= 80]
            if cand_pages:
                ex, sc = _extract_clean_lyrics_scored(cand_pages, song_query=q, max_chars=max_chars)
                if ex and (sc, len(ex)) > best_key:
                    best_key = (sc, len(ex))
                    best_excerpt = ex
                    best_url = u
            if u and len(rc) < 180:
                urls_to_extract.append(u)
        if best_excerpt:
            return best_excerpt, best_url
        if urls_to_extract:
            ext = await free_web_extract(urls_to_extract[:3], max_chars=8000, timeout=14.0)
            for it in (ext or {}).get("pages") or ():
                u = str(it.get("url") or "").strip()
                ex, sc = _extract_clean_lyrics_scored([str(it.get("content") or "")], song_query=q, max_chars=max_chars)
                if ex and (sc, len(ex)) > best_key:
                    best_key = (sc, len(ex))
                    best_excerpt = ex
                    best_url = u
            if best_excerpt:
                return best_excerpt, best_url
    except Exception as e:
        log.debug("resolve_lyrics_for_voice failed for %r: %s", q, e)
    return "", ""


async def resolve_lyrics_for_voice(executor: Any, song_query: str, *, max_chars: int = 420) -> str:
    """Backwards-compatible wrapper returning clean verified lyrics text (or empty string)."""
    ex, _ = await resolve_lyrics_for_voice_detailed(executor, song_query, max_chars=max_chars)
    return ex


async def deep_binary_search_oldest_user_msgs(
    client: Any,
    chat_id: int,
    from_user_id: int,
    oldest_found_id: int,
    *,
    per_topic_cap: int = 5,
    target_tid: int = 0,
    include_service: bool = False,
    server_total: int = 0,
    is_skipped_service: Any = None,
) -> tuple[list[Any], bool, bool]:
    """Probe `< oldest_found_id` via `SearchRequest(max_id=...)` to break past Telegram's ~10k
    SearchRequest window on large supergroups, binary-searching down to the TRUE #1 message in <=22 RPCs.

    Returns `(found_msgs, deep_bsearch_used, server_capped)`.
    """
    # Telethon's get_messages(reply_to=tid, from_user=..., limit=1) uses GetRepliesRequest(limit=1)
    # with client-side author filtering, so a 1-message probe returns false empties on forum topics.
    if oldest_found_id <= 1 or target_tid > 0 or not hasattr(client, "get_messages"):
        return [], False, (server_total >= 9000)

    def _mk_probe(mid_v: int) -> dict[str, Any]:
        return {"from_user": int(from_user_id), "max_id": int(mid_v), "limit": 1}

    probe_res = list(await client.get_messages(chat_id, **_mk_probe(oldest_found_id)) or [])
    older_hit = next(
        (x for x in probe_res if x and getattr(x, "id", 0) and int(x.id) < oldest_found_id),
        None,
    )
    if older_hit is None:
        return [], False, (server_total >= 9000)

    best_msg = older_hit
    best_id = int(older_hit.id)
    lo, hi = 1, best_id
    for _ in range(22):
        if lo >= hi:
            break
        mid_probe = (lo + hi + 1) // 2
        bs_res = list(await client.get_messages(chat_id, **_mk_probe(mid_probe)) or [])
        bs_hit = next(
            (x for x in bs_res if x and getattr(x, "id", 0) and int(x.id) < mid_probe),
            None,
        )
        if bs_hit is not None:
            best_msg = bs_hit
            best_id = int(bs_hit.id)
            hi = best_id
        else:
            lo = mid_probe

    out_msgs: list[Any] = []
    if not (callable(is_skipped_service) and is_skipped_service(best_msg)):
        out_msgs.append(best_msg)
    if (per_topic_cap > len(out_msgs)) and hasattr(client, "iter_messages"):
        fol_kw: dict[str, Any] = {
            "from_user": int(from_user_id),
            "min_id": max(1, best_id - 1) if best_id <= 1 else (best_id - 1),
            "reverse": True,
            "limit": per_topic_cap + (10 if not include_service else 0),
        }
        try:
            async for fm in client.iter_messages(chat_id, **fol_kw):
                if not fm or int(fm.id) <= best_id:
                    continue
                if callable(is_skipped_service) and is_skipped_service(fm):
                    continue
                out_msgs.append(fm)
                if len(out_msgs) >= per_topic_cap:
                    break
        except Exception:
            pass
    return out_msgs, True, False


async def art_source_usernames(db, entries, destination):
    names = {}
    for cid in {int(e.get("chat_id") or destination) for e in entries}:
        if cid < 0 and cid != destination:
            try:
                names[cid] = (await db.get_chat(cid) or {}).get("username") or ""
            except Exception:
                # A missing public name can still use the native supergroup URL.
                continue
    return names


def format_art_refs_caption(
    ref_entries: Sequence[dict[str, Any]],
    *,
    chat_id: int,
    chat_username: str = "",
    allow_tg_links: bool = True,
    as_html: bool = False,
    chat_usernames: dict[int, str] | None = None,
) -> str:
    """Pocket Bitik-style transparent reference attribution caption for generated images/sets.

    Lists:
    - Chat message / vault references with clickable Telegram links (respecting `allow_tg_links`),
    - Web references with clickable domain links,
    - Participant Telegram avatars used,
    - Lore / local files (if any).
    """
    import html as _html
    from urllib.parse import urlparse
    from ..burst_sender import build_tg_msg_url

    def _clean(s: str, lim: int = 44) -> str:
        out = re.sub(r"[\[\]\(\)\r\n]+", " ", str(s or "")).strip()
        out = re.sub(r"\s+", " ", out)
        return (out[: lim - 1].rstrip() + "…") if len(out) > lim else out

    def _link(label: str, url: str) -> str:
        lbl = _clean(label, 48)
        u = str(url or "").strip()
        scheme = (urlparse(u).scheme or "").lower() if u else ""
        if not u or scheme not in ("http", "https"):
            return _html.escape(lbl) if as_html else lbl
        if as_html:
            return f'<a href="{_html.escape(u, quote=True)}">{_html.escape(lbl)}</a>'
        u_md = u.replace(" ", "%20").replace("(", "%28").replace(")", "%29")
        return f"[{lbl}]({u_md})"

    chat_items: list[str] = []
    web_items: list[str] = []
    avatar_items: list[str] = []
    other_items: list[str] = []
    seen: set[str] = set()

    for ent in list(ref_entries or []):
        kind = str(ent.get("kind") or "")
        if kind in ("chat_msg", "vault"):
            src_cid = int(ent.get("chat_id") or chat_id)
            mid = int(ent.get("msg_id" if kind == "chat_msg" else "source_msg_id") or 0)
            if mid <= 0 and kind == "chat_msg":
                continue
            mv_id = int(ent.get("media_id") or 0)
            key = f"msg:{src_cid}:{mid}" if mid > 0 else f"vault:{src_cid}:{mv_id}"
            if key in seen:
                continue
            seen.add(key)
            label = f"#{mid}" if mid > 0 else f"сейф #{mv_id}"
            if src_cid > 0 and src_cid != chat_id:
                chat_items.append(label)
                continue
            extra = _clean(ent.get("label") or ent.get("title") or "", 28)
            if extra:
                label += f" ({extra})"
            username = (ent.get("chat_username") or (chat_usernames or {}).get(src_cid)
                        or (chat_username if src_cid == chat_id else ""))
            url = build_tg_msg_url(src_cid, mid, username) if allow_tg_links and mid > 0 else ""
            chat_items.append(_link(label, url))
        elif kind == "web_url":
            u = str(ent.get("url") or "").strip()
            if not u or f"url:{u}" in seen:
                continue
            seen.add(f"url:{u}")
            host = (urlparse(u).netloc or "").lower().removeprefix("www.") or "ссылка"
            if "wikia.nocookie.net" in host:
                host = "fandom.com"
            elif "pinimg.com" in host:
                host = "pinterest.com"
            web_items.append(_link(host, u))
        elif kind == "avatar":
            nm = _clean(ent.get("name") or "", 32)
            un = _clean(str(ent.get("username") or "").lstrip("@"), 28)
            if not nm and not un:
                continue
            key = f"av:{(un or nm).lower()}"
            if key in seen:
                continue
            seen.add(key)
            disp = f"{nm} (@{un})" if (nm and un) else (f"@{un}" if un else nm)
            avatar_items.append(_html.escape(disp) if as_html else disp)
        elif kind in ("lore", "file"):
            lbl = _clean(ent.get("title") or ent.get("name") or "", 34)
            if lbl and f"oth:{lbl}" not in seen:
                seen.add(f"oth:{lbl}")
                pref = "лор" if kind == "lore" else "файл"
                t = f"{pref} «{lbl}»"
                other_items.append(_html.escape(t) if as_html else t)

    if not (chat_items or web_items or avatar_items or other_items):
        return "🎨 Без референсов (с нуля)"

    b_open, b_close = ("<b>", "</b>") if as_html else ("**", "**")
    max_total = 920
    lines = [f"📎 {b_open}Референсы:{b_close}"]
    used = len(lines[0])

    def _append_section(title: str, items: list[str]) -> None:
        nonlocal used
        if not items:
            return
        prefix = f"• {b_open}{title}:{b_close} "
        capped = items
        chosen: list[str] = []
        for idx_it, it in enumerate(capped):
            rem_after = len(capped) - idx_it - 1
            tail_hint = f" (+ ещё {rem_after + 1})" if rem_after >= 0 else ""
            cand_line = prefix + ", ".join(chosen + [it])
            # Keep budget room so no HTML <a>/<b> or Markdown [...](...) token is EVER sliced mid-tag
            if used + 1 + len(cand_line) <= max_total:
                chosen.append(it)
            else:
                if chosen:
                    suffix = f" (+ ещё {len(capped) - len(chosen)})"
                    if used + 1 + len(prefix + ", ".join(chosen) + suffix) <= max_total:
                        chosen[-1] = chosen[-1]  # keep clean
                        line_out = prefix + ", ".join(chosen) + suffix
                    else:
                        line_out = prefix + ", ".join(chosen)
                    lines.append(line_out)
                    used += 1 + len(line_out)
                elif used + 1 + len(prefix) + len(tail_hint) + 8 <= max_total:
                    line_out = prefix + f"{len(capped)} шт."
                    lines.append(line_out)
                    used += 1 + len(line_out)
                return
        if chosen:
            line_out = prefix + ", ".join(chosen)
            lines.append(line_out)
            used += 1 + len(line_out)

    _append_section("Из чата", chat_items)
    _append_section("Из интернета", web_items)
    _append_section("Аватарки", avatar_items)
    _append_section("Прочее", other_items)

    return "\n".join(lines)


def format_art_Entry_short(ent: Any) -> str:
    if isinstance(ent, str):
        return ent.strip()[:80]
    if not isinstance(ent, dict):
        return ""
    kind = str(ent.get("kind") or "")
    if kind == "chat_msg":
        mid = int(ent.get("msg_id") or 0)
        lbl = str(ent.get("label") or "").strip()[:24]
        return f"сообщ.#{mid}" + (f" ({lbl})" if lbl else "")
    if kind == "vault":
        mv_id = int(ent.get("media_id") or 0)
        smid = int(ent.get("source_msg_id") or 0)
        t = str(ent.get("title") or "").strip()[:28]
        src = f"сейф#{mv_id}" + (f"/сообщ.#{smid}" if smid > 0 else "")
        return f"{src} ({t})" if t else src
    if kind == "web_url":
        return f"веб ({str(ent.get('url') or '')[:70]})"
    if kind == "avatar":
        nm = str(ent.get("name") or "").strip()[:30]
        un = str(ent.get("username") or "").strip().lstrip("@")[:24]
        return f"аватар {nm} (@{un})" if (nm and un) else f"аватар {nm or ('@' + un)}"
    if kind in ("lore", "file"):
        return f"{'лор' if kind == 'lore' else 'файл'} «{str(ent.get('title') or ent.get('name') or '')[:32]}»"
    return ""


def format_art_generation_meta(
    gen: dict[str, Any],
    *,
    max_req: int = 620,
    max_prompt: int = 680,
) -> str:
    """Format full untruncated metadata of a Slavik-generated image/sticker-set for context & follow-up edits."""
    if not gen:
        return ""
    mid = int(gen.get("msg_id") or 0)
    kind = str(gen.get("kind") or "photo")
    edit_lbl = " [правка существующего арта]" if gen.get("edit_mode") else ""
    raw_refs = gen.get("refs") or []
    ref_parts = [s for s in (format_art_Entry_short(x) for x in raw_refs) if s]
    refs_s = ", ".join(ref_parts) if ref_parts else "без рефов (с нуля)"
    req_s = re.sub(r"\s+", " ", str(gen.get("raw_request") or "")).strip()[:max_req]
    prm_s = re.sub(r"\s+", " ", str(gen.get("scene_prompt") or "")).strip()[:max_prompt]
    notes_s = re.sub(r"\s+", " ", str(gen.get("ref_notes") or "")).strip()[:240]
    qa_s = re.sub(r"\s+", " ", str(gen.get("qa_verdict") or "")).strip()[:200]
    bits = [f"• Арт #{mid} ({kind}{edit_lbl}) | Рефы: [{refs_s}]"]
    if qa_s:
        bits.append(f"самопроверка: {qa_s}")
    if notes_s:
        bits.append(f"директивы рефов: «{notes_s}»")
    if req_s:
        bits.append(f"запрос: «{req_s}»")
    if prm_s and prm_s.lower() != req_s.lower():
        bits.append(f"сцена/промпт: «{prm_s}»")
    return " | ".join(bits)


def format_art_generation_compact(gen: dict[str, Any]) -> str:
    """One-line compact index entry for older generated art (full details remain in chat_inspect_image)."""
    if not gen:
        return ""
    mid = int(gen.get("msg_id") or 0)
    kind = str(gen.get("kind") or "photo")
    raw_refs = gen.get("refs") or []
    ref_parts = [s for s in (format_art_Entry_short(x) for x in raw_refs) if s]
    refs_s = ", ".join(ref_parts[:4]) + (f" (+{len(ref_parts) - 4})" if len(ref_parts) > 4 else "") if ref_parts else "с нуля"
    req_s = re.sub(r"\s+", " ", str(gen.get("raw_request") or "")).strip()[:85]
    return f"• Арт #{mid} ({kind}) | рефы: [{refs_s}] | «{req_s}» (детали: chat_inspect_image(#{mid}))"


ART_REF_RULE = (
    "Просят новую сцену, продолжение или «ещё»: в рефы бери оригиналы героев, а не свой прошлый арт, с него переезжают поза, ракурс и фон. "
    "Наряд, место и манеру из прошлых кадров опиши словами в prompt, а позу, план и ракурс придумай другие. "
    "Свой арт нужен рефом для правки (edit_mode=true), если человек просит именно это оформление или оригинала у героя нет."
)


def format_art_originals(gens: Any) -> str:
    """Ready-to-pass sources behind Slavik's own pictures (full URLs, so a canon reference can be used again)."""
    merged: dict[int, dict[str, Any]] = {}
    for gen in gens or []:
        for grp in (gen or {}).get("originals") or []:
            row = merged.setdefault(int(grp.get("art") or 0), {"grp": grp, "for": []})
            row["for"].append(int(gen.get("msg_id") or 0))
    lines: list[str] = []
    for row in list(merged.values())[-5:]:
        args: dict[str, list[Any]] = {}
        for ref in row["grp"]["refs"]:
            key, val = {
                "chat_msg": ("ref_msg_ids", ref.get("msg_id")),
                "vault": ("ref_media_ids", ref.get("media_id")),
                "web_url": ("ref_urls", ref.get("url")),
                "avatar": ("participant_names", ref.get("name")),
            }.get(str(ref.get("kind") or ""), ("", None))
            if key and val and val not in args.setdefault(key, []):
                args[key].append(val)
        if not args:
            continue
        call = ", ".join(f"{k}={json.dumps(v, ensure_ascii=False)}" for k, v in args.items())
        notes = re.sub(r"\s+", " ", row["grp"]["notes"]).strip()[:170]
        who = ", ".join(f"#{m}" for m in dict.fromkeys(row["for"]))
        lines.append(f"• для {who}: {call}" + (f" («{notes}»)" if notes else ""))
    return "ОРИГИНАЛЫ, с которых всё рисовалось:\n" + "\n".join(lines) if lines else ""


def format_reactions_inline(reactions_data: Any, *, owner_id: int = 0) -> str:
    """Render reactions (`reactions_json` string, summary dict, or Telethon list) into compact readable form."""
    import json as _json

    if not reactions_data:
        return ""
    obj: Any = reactions_data
    if isinstance(obj, str):
        try:
            obj = _json.loads(obj)
        except Exception:
            return ""
    if isinstance(obj, list):
        parts_l = []
        for item in obj[:8]:
            if isinstance(item, dict):
                em = str(item.get("emoji") or "").strip()
                cnt = int(item.get("count") or 0)
                if em and cnt > 0:
                    parts_l.append(f"{em}×{cnt}" if cnt > 1 else em)
        return ", ".join(parts_l)
    if not isinstance(obj, dict):
        return ""
    counts = obj.get("counts") if isinstance(obj.get("counts"), dict) else {}
    peers = obj.get("peers") if isinstance(obj.get("peers"), list) else []
    by_emoji: dict[str, list[str]] = {}
    for p in peers:
        if not isinstance(p, dict):
            continue
        em = str(p.get("emoji") or "").strip()
        if not em:
            continue
        uid = int(p.get("uid") or p.get("user_id") or 0)
        if p.get("self") or p.get("is_bot_self"):
            who = "ты"
        elif owner_id and uid == int(owner_id):
            who = "Embro"
        else:
            who = str(p.get("name") or p.get("user_name") or (f"id={uid}" if uid else "участник")).strip()[:28]
        lst = by_emoji.setdefault(em, [])
        if who and who not in lst:
            lst.append(who)
    all_emojis = list(dict.fromkeys([*counts.keys(), *by_emoji.keys()]))
    rendered: list[str] = []
    for em in all_emojis[:8]:
        cnt = max(int(counts.get(em) or 0), len(by_emoji.get(em) or []))
        names = by_emoji.get(em) or []
        head = f"{em}×{cnt}" if cnt > 1 else em
        if names:
            extra_anon = cnt - len(names)
            names_s = ", ".join(names[:5]) + (f" +{extra_anon}" if extra_anon > 0 else "")
            rendered.append(f"{head} ({names_s})")
        elif cnt > 0:
            rendered.append(head)
    return ", ".join(rendered)


def _sniff_raw_mime(img_bytes: bytes, fallback: str = "image/jpeg") -> str:
    if img_bytes[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if img_bytes[:4] == b"RIFF" and img_bytes[8:12] == b"WEBP":
        return "image/webp"
    if img_bytes[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    return fallback or "image/jpeg"


def stamp_avatar_reference_banner(img_bytes: bytes, label_text: str, *, orig_mime: str = "") -> tuple[bytes, str]:
    """Add a crisp top identification nameplate to an avatar reference image so image/edit models never swap faces."""
    try:
        with Image.open(io.BytesIO(img_bytes)) as im:
            if im.mode in ("RGBA", "LA", "P"):
                bg = Image.new("RGB", im.size, (16, 18, 24))
                rgba = im.convert("RGBA")
                bg.paste(rgba, mask=rgba.split()[-1])
                rgb = bg
            else:
                rgb = im.convert("RGB")
        w, h = rgb.size
        target_w = max(320, min(640, w))
        target_h = max(1, int(round(h * (target_w / max(1, w)))))
        if (w, h) != (target_w, target_h):
            rgb = rgb.resize((target_w, target_h), Image.Resampling.LANCZOS)
        banner_h = 38
        canvas = Image.new("RGB", (target_w, target_h + banner_h), (16, 18, 24))
        draw = ImageDraw.Draw(canvas)
        font = _load_bold_font(17)
        clean_lbl = re.sub(r"\s+", " ", str(label_text or "")).strip()[:42]
        draw.text((10, 9), f"AVATAR: {clean_lbl}", fill=(255, 238, 130), font=font)
        canvas.paste(rgb, (0, banner_h))
        buf = io.BytesIO()
        canvas.save(buf, format="JPEG", quality=90)
        return buf.getvalue(), "image/jpeg"
    except Exception:
        return img_bytes, _sniff_raw_mime(img_bytes, orig_mime or "image/jpeg")


# Legacy layout API only. Live renderers use ReferencePlan and the negotiated route.
REF_IMAGE_SLOTS = 6
MAX_CAST_AVATARS = 12        # max avatars one cast-sheet image holds when only 1 slot is free
AVATARS_PER_SHEET = 6        # preferred max avatars per 416px cast sheet for crisp face fidelity
MAX_CAST_SHEETS = 3          # up to 3 cast sheets across free slots -> 18 crisp avatars, 0 MB disk
MAX_ART_PARTICIPANTS = MAX_CAST_SHEETS * AVATARS_PER_SHEET


def layout_ref_slots(explicit: Sequence[str], avatars: Sequence[str], cap: int = REF_IMAGE_SLOTS
                     ) -> tuple[list[str], list[str], list[str], list[str]]:
    """Split references over the generator's image slots (backwards-compatible single-sheet layout).
    Returns (explicit_used, avatars_single, avatars_in_sheet, dropped)."""
    ex, singles, sheets, dropped = layout_ref_slots_multi(
        explicit, avatars, cap=cap, max_sheets=1, reserve_for_avatars=False
    )
    flat_sheet = [a for sh in sheets for a in sh]
    return ex, singles, flat_sheet, dropped


def layout_ref_slots_multi(
    explicit: Sequence[str],
    avatars: Sequence[str],
    cap: int = REF_IMAGE_SLOTS,
    *,
    max_sheets: int = MAX_CAST_SHEETS,
    per_sheet: int = AVATARS_PER_SHEET,
    reserve_for_avatars: bool = True,
) -> tuple[list[str], list[str], list[list[str]], list[str]]:
    """Split references over the generator's image slots: explicit refs keep priority, while
    `reserve_for_avatars=True` guarantees at least 1 slot (or 2 slots when >MAX_CAST_AVATARS avatars
    are requested and `max_sheets >= 2`) for requested participant avatars so 6 explicit refs never
    starve 100% of requested people. Overflow avatars pack across up to `max_sheets` balanced
    captioned cast-sheet images.
    Returns (explicit_used, avatars_single, cast_sheets, dropped)."""
    avs = list(avatars)
    raw_ex = list(explicit)
    ex_cap = int(cap)
    if reserve_for_avatars and avs and raw_ex and cap >= 2:
        reserve_av = 2 if (len(avs) > MAX_CAST_AVATARS and int(max_sheets or 1) >= 2 and cap >= 4) else 1
        ex_cap = max(1, cap - reserve_av)
    ex = raw_ex[:ex_cap]
    dropped = raw_ex[ex_cap:]
    free = cap - len(ex)
    if free <= 0:
        return ex, [], [], dropped + avs
    if len(avs) <= free:
        return ex, avs, [], dropped

    # Pick minimum sheet count (1..min(free, max_sheets)) so every sheet stays <= per_sheet when possible,
    # keeping maximum dedicated single-avatar slots for lead characters!
    max_sh = max(1, min(free, int(max_sheets or 1)))
    chosen_sheets = 1
    for n_sh in range(1, max_sh + 1):
        rem_singles = free - n_sh
        overflow = len(avs) - rem_singles
        if overflow <= n_sh * per_sheet:
            chosen_sheets = n_sh
            break
        chosen_sheets = n_sh

    singles = avs[: max(0, free - chosen_sheets)]
    rest = avs[len(singles):]
    # Hard per-sheet upper cap: MAX_CAST_AVATARS when 1 sheet is forced, otherwise max(per_sheet, 8)
    sheet_cap = MAX_CAST_AVATARS if chosen_sheets == 1 else max(per_sheet, 8)
    usable_rest = rest[: chosen_sheets * sheet_cap]
    extra_drop = rest[len(usable_rest):]

    # Distribute usable_rest evenly across `chosen_sheets` (e.g. 12 avatars -> 6 + 6 instead of 8 + 4)
    sheets: list[list[str]] = []
    if usable_rest:
        base_sz = len(usable_rest) // chosen_sheets
        rem_sz = len(usable_rest) % chosen_sheets
        idx = 0
        for i in range(chosen_sheets):
            sz = base_sz + (1 if i < rem_sz else 0)
            if sz > 0:
                sheets.append(usable_rest[idx : idx + sz])
                idx += sz
    return ex, singles, sheets, dropped + extra_drop


def make_avatar_cast_sheet_detailed(
    items: Sequence[tuple[str, bytes, str]], tile: int = 256
) -> tuple[Optional[tuple[bytes, str]], list[int], list[int]]:
    """Build a captioned cast-sheet image and return `(sheet_or_None, ok_indices, failed_indices)`.
    Never fabricates a blank sheet when zero avatars decode successfully."""
    from PIL import ImageOps as _ImgOps
    decoded: list[tuple[int, str, Image.Image]] = []
    failed_indices: list[int] = []
    for idx, (label, raw, _mime) in enumerate(items):
        try:
            with Image.open(io.BytesIO(raw)) as im0:
                im = _ImgOps.exif_transpose(im0)
                if im.mode in ("RGBA", "LA", "P"):
                    rgba = im.convert("RGBA")
                    rgb = Image.new("RGB", rgba.size, (32, 36, 44))
                    rgb.paste(rgba, mask=rgba.split()[-1])
                else:
                    rgb = im.convert("RGB")
                rgb.thumbnail((tile - 8, tile - 8), Image.Resampling.LANCZOS)
                decoded.append((idx, str(label or ""), rgb))
        except Exception:
            failed_indices.append(idx)
            continue
    if not decoded:
        return None, [], failed_indices
    n = len(decoded)
    cols = min(4, max(2, math.ceil(math.sqrt(n))))
    rows = math.ceil(n / cols)
    cap_h = 40 if tile >= 360 else 34
    sheet = Image.new("RGB", (cols * tile, rows * (tile + cap_h)), (24, 27, 34))
    draw = ImageDraw.Draw(sheet)
    try:
        font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 20 if tile >= 360 else 16)
    except Exception:
        font = ImageFont.load_default()
    for pos, (_idx, lbl, rgb) in enumerate(decoded):
        r, c = divmod(pos, cols)
        x0, y0 = c * tile, r * (tile + cap_h)
        ox = x0 + (tile - rgb.width) // 2
        oy = y0 + (tile - rgb.height) // 2
        sheet.paste(rgb, (ox, oy))
        draw.rectangle([x0, y0 + tile, x0 + tile, y0 + tile + cap_h], fill=(16, 18, 24))
        cap = f"{pos + 1}. {lbl[:22]}"
        draw.text((x0 + 8, y0 + tile + 8), cap, fill=(242, 245, 250), font=font)
    buf = io.BytesIO()
    sheet.save(buf, format="JPEG", quality=92, optimize=True)
    return (buf.getvalue(), "image/jpeg"), [i for i, _, _ in decoded], failed_indices


def make_avatar_cast_sheet(items: Sequence[tuple[str, bytes, str]], tile: int = 256) -> tuple[bytes, str]:
    """Backwards-compatible wrapper returning `(jpeg_bytes, 'image/jpeg')`."""
    res, _, _ = make_avatar_cast_sheet_detailed(items, tile=tile)
    if res is not None:
        return res
    buf = io.BytesIO()
    Image.new("RGB", (tile, tile), (32, 36, 44)).save(buf, format="JPEG", quality=92)
    return buf.getvalue(), "image/jpeg"


EMOJI_MOOD_KEYWORDS: dict[str, str] = {
    "😂": "смех угар ор ржач ахах смешно",
    "🤣": "смех истерика ор вголос ржач",
    "💀": "череп кринж угар сдох мертв пиздец",
    "😭": "слезы плач грусть рыдаю боль драма",
    "🤡": "клоун цирк кринж тупость подкол",
    "🔥": "огонь база кайф мощно годно топ",
    "❤️": "сердце любовь милота тепло спасибо",
    "🥰": "милота нежность уют обожаю",
    "👍": "лайк ок база согласен добро",
    "👎": "дизлайк отстой мимо фу",
    "🤨": "скепсис подозрение бровь сомнение че",
    "🗿": "моаи база покерфейс камень невозмутимо",
    "😎": "крутой база очки уверенно кайф",
    "😡": "злость бесит ярость горит бомбит",
    "🤬": "мат ярость горит бомбит злость",
    "🤔": "думаю хм задумчивость вопрос логика",
    "👀": "глаза смотрю палю интрига интересно",
    "🎉": "праздник ура победа поздравляю",
    "😴": "сон скука спать зеваю устал",
    "🤦": "фейспалм рукалицо кринж тупняк",
    "🤷": "хз пожимаю плечами нутакое",
    "😱": "шок испуг жесть офигеть",
    "😏": "ухмылка намек хитро ехидно",
    "🫡": "честь принято база уважение",
    "🤓": "душный ботаник факт очки зануда",
    "💩": "какашка кринж вброс треш",
}

STANDARD_TG_REACTIONS: frozenset[str] = frozenset({
    "👍", "👎", "❤️", "🔥", "🥰", "👏", "😁", "🤔", "🤯", "😱", "🤬", "😢",
    "🎉", "🤩", "🤮", "💩", "🙏", "👌", "🕊", "🤡", "🥱", "🥴", "😍", "🐳",
    "❤️‍🔥", "🌚", "🌭", "💯", "🤣", "⚡", "🍌", "🏆", "💔", "🤨", "😐", "🍓",
    "🍾", "💋", "🖕", "😈", "😴", "😭", "🤓", "👻", "👨‍💻", "👀", "🎃", "🙈",
    "😇", "😨", "🤝", "✍️", "🤗", "🫡", "🎅", "🎄", "☃️", "💅", "🤪", "🗿",
})

_REACTION_FALLBACK_MAP: dict[str, str] = {
    "😂": "🤣",
    "💀": "🗿",
    "😎": "🔥",
    "🤦": "🙈",
    "🤦‍♂️": "🙈",
    "🤦‍♀️": "🙈",
    "🤷": "😐",
    "🤷‍♂️": "😐",
    "😏": "🌚",
    "😡": "🤬",
}


def normalize_tg_reaction_emoji(raw_emoji: str) -> str:
    """Normalize any emoji into a guaranteed Telegram-supported standard reaction emoticon."""
    em = (raw_emoji or "").strip()
    if not em:
        return "👍"
    if em in STANDARD_TG_REACTIONS:
        return em
    if em in _REACTION_FALLBACK_MAP:
        return _REACTION_FALLBACK_MAP[em]
    # Strip VS16 variation selector check
    no_vs = em.replace("\ufe0f", "")
    for cand in STANDARD_TG_REACTIONS:
        if cand.replace("\ufe0f", "") == no_vs:
            return cand
    for k, v in _REACTION_FALLBACK_MAP.items():
        if k.replace("\ufe0f", "") == no_vs:
            return v
    return "🔥"


_REACTION_REMOVE_TOKENS = frozenset({"", "remove", "none", "clear", "unreact", "delete", "убрать", "снять", "удали", "удалить", "-"})


def is_reaction_remove_token(val: str) -> bool:
    """Return True when a reaction token explicitly requests removing Slavik's own reaction."""
    return (val or "").strip().lower() in _REACTION_REMOVE_TOKENS


_INLINE_REACT_RE = re.compile(
    r"\[\s*react(?:\s+#(\d+))?\s*:\s*([^\[\]\r\n]{1,16}?)\s*\]",
    flags=re.I,
)


def extract_inline_reactions(text: str, default_msg_id: int) -> tuple[str, list[tuple[int, str]]]:
    """Strip inline `[react: 🔥]` / `[react #123: 🤡]` / `[react #123: remove]` tags from LLM reply.

    Leaves normal technical text like `[React: hooks]` or `[React 19: SSR]` completely untouched.
    Returns `(clean_text, [(msg_id, emoji_or_empty_for_remove)])`.
    """
    if not text or "react" not in text.lower():
        return text or "", []
    found: list[tuple[int, str]] = []
    seen: set[tuple[int, str]] = set()

    def _sub(m: re.Match[str]) -> str:
        raw_id = m.group(1)
        raw_em = (m.group(2) or "").strip()
        em_tok = raw_em.split()[0][:10] if raw_em.split() else ""
        if not em_tok:
            return m.group(0)
        is_rem = is_reaction_remove_token(em_tok)
        has_non_ascii = any(ord(ch) > 127 for ch in em_tok)
        # Never strip plain ASCII words like "[React: hooks]" or "[React: SSR]"
        if not is_rem and not has_non_ascii:
            return m.group(0)
        mid = int(raw_id) if (raw_id and raw_id.isdigit() and int(raw_id) > 0) else int(default_msg_id or 0)
        if mid > 0:
            norm_em = "" if is_rem else normalize_tg_reaction_emoji(em_tok)
            if (mid, norm_em) not in seen and len(found) < 2:
                seen.add((mid, norm_em))
                found.append((mid, norm_em))
        return " "

    cleaned = _INLINE_REACT_RE.sub(_sub, text)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned).strip()
    return cleaned, found


_INLINE_STICKER_RE = re.compile(
    r"\[\s*(sticker|gif|стикер|гифка|гиф)\s*:\s*([^\[\]\r\n]{1,90}?)\s*\]",
    flags=re.I,
)
_CODE_SPAN_SPLIT_RE = re.compile(r"(```[\s\S]*?```|`[^`\r\n]+`)")


def extract_inline_stickers(text: str) -> tuple[str, list[tuple[str, str]]]:
    """Strip inline `[sticker: <doc_id or query>]` and `[gif: <doc_id or query>]` tags from LLM reply.

    Allows Slavik to send a sticker or GIF naturally in a single LLM pass (zero extra tool roundtrips),
    either solo (empty remaining text) or paired with a short quip. Leaves fenced/inline code untouched.
    Returns `(clean_text, [(kind, value)])` capped at 1 media tag per turn to prevent sticker spam.
    """
    if not text:
        return "", []
    low = text.lower()
    if not any(k in low for k in ("sticker", "gif", "стикер", "гиф")):
        return text, []

    found: list[tuple[str, str]] = []

    def _sub(m: re.Match[str]) -> str:
        raw_k = (m.group(1) or "").strip().lower()
        val = re.sub(r"\s+", " ", (m.group(2) or "")).strip().strip("«»\"'")
        if not val or len(val) > 85:
            return m.group(0)
        # Never mistake copied chat history labels like "[стикер: Стикер 🐈 из пака ...]" or prose quotes for outgoing tags
        val_l = val.lower()
        if raw_k in ("стикер", "гиф", "гифка"):
            is_id_val = bool(re.fullmatch(r"(?:(?:doc_?id|id)\s*=\s*)?\d{5,22}", val, flags=re.I))
            if not is_id_val and (
                val_l.startswith(("стикер ", "гифка ", "фото ", "видео "))
                or "из пака" in val_l
                or len(val.split()) > 3
            ):
                return m.group(0)
        kind = "gif" if raw_k in ("gif", "гиф", "гифка") else "sticker"
        # Accept doc_id=12345 syntax gracefully too
        m_id = re.fullmatch(r"(?:doc_?id|id)\s*=\s*(\d{5,22})", val, flags=re.I)
        if m_id:
            val = m_id.group(1)
        if not found:
            found.append((kind, val))
        return " "

    parts = _CODE_SPAN_SPLIT_RE.split(text)
    for i in range(0, len(parts), 2):
        parts[i] = _INLINE_STICKER_RE.sub(_sub, parts[i])
    cleaned = "".join(parts)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned, found


def enrich_sticker_mood_tags(alt_emoji: str, pack_title: str = "") -> str:
    """Build rich searchable mood tags for any installed Telegram sticker from its emoji + pack title."""
    em = (alt_emoji or "").strip()
    words: list[str] = []
    if em:
        words.append(em)
        for k, kw in EMOJI_MOOD_KEYWORDS.items():
            if k in em or k.replace("\ufe0f", "") in em.replace("\ufe0f", ""):
                words.append(kw)
    pt = re.sub(r"\s+", " ", (pack_title or "").strip())[:60]
    if pt:
        words.append(pt.lower())
    return " ".join(dict.fromkeys(" ".join(words).split()))[:180]
