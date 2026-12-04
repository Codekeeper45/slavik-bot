"""v9.6 Batch Tool Helpers:
  - build_labeled_contact_sheet(): merges 2..6 images into 1 crisp numbered PIL sheet for 1-call Vision inspection
  - resolve_lyrics_for_voice(): server-side lyrics resolver for `send_voice(lyrics_query=...)` so OpenAI-family
    models (gpt-6.1-terra) never hit output-token copyright refusal when asked to sing a real song!
"""
from __future__ import annotations

import io
import logging
import math
import re
from typing import Any, Optional, Sequence

from PIL import Image, ImageDraw, ImageFont

log = logging.getLogger("slavik.batch_helpers")


def build_labeled_contact_sheet(
    labeled_images: Sequence[tuple[str, bytes]],
    *,
    cell_size: tuple[int, int] = (460, 460),
    max_cols: int = 3,
) -> Optional[bytes]:
    """Compose 2..6 labeled images into a single clean JPEG contact sheet (~35ms) for 1-shot VLM inspection."""
    items = [(str(lbl), raw) for lbl, raw in labeled_images if raw][:6]
    if not items:
        return None
    n = len(items)
    cols = min(max_cols, n)
    rows = math.ceil(n / cols)
    cw, ch = cell_size
    banner_h = 34
    pad = 10
    total_w = cols * cw + (cols + 1) * pad
    total_h = rows * (ch + banner_h) + (rows + 1) * pad

    sheet = Image.new("RGB", (total_w, total_h), (18, 20, 26))
    draw = ImageDraw.Draw(sheet)
    try:
        font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 18)
    except Exception:
        font = ImageFont.load_default()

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
    r"перевод|аккорды|похожие песни|подписаться|поделиться|слушать|скачать|текст песни|lyrics\s*$|"
    r"\[(?:verse|chorus|куплет|припев|бридж|интро|аутро|outro|intro|bridge|pre-chorus)[^\]]*\]$)",
    re.I,
)


def _extract_clean_lyrics_excerpt(raw_pages: Sequence[str], *, max_chars: int = 420) -> str:
    """Extract a clean, singable 4-10 line verse/chorus excerpt from raw lyrics markdown/HTML text."""
    best_block: list[str] = []
    for page in raw_pages:
        if not page:
            continue
        lines = [re.sub(r"[#*_`>]+", "", ln).strip() for ln in page.splitlines()]
        cur_block: list[str] = []
        for ln in lines:
            if not ln or len(ln) > 110 or _LYRICS_NOISE_LINE_RE.match(ln):
                if len(cur_block) >= 4:
                    # Prefer lyrical blocks with medium line lengths (12..72 chars)
                    if len(cur_block) > len(best_block):
                        best_block = list(cur_block)
                        if len(best_block) >= 8:
                            break
                cur_block = []
                continue
            # Skip navigation links / menu crumbs
            if ln.count("|") >= 2 or ln.count(" / ") >= 2 or "http://" in ln or "https://" in ln:
                continue
            if sum(1 for ch in ln if ch.isalpha()) >= 6:
                cur_block.append(ln)
        if len(cur_block) >= 4 and len(cur_block) > len(best_block):
            best_block = list(cur_block)
        if len(best_block) >= 8:
            break

    if not best_block:
        return ""
    out_lines: list[str] = []
    total = 0
    for ln in best_block[:10]:
        if total + len(ln) + 2 > max_chars and len(out_lines) >= 4:
            break
        out_lines.append(ln)
        total += len(ln) + 2
    return "\n".join(out_lines)


async def resolve_lyrics_for_voice(executor: Any, song_query: str, *, max_chars: int = 420) -> str:
    """Server-side song lyrics lookup for `send_voice(lyrics_query=...)`.
    Finds real song lyrics via Tavily search+extract directly in the tool layer so main GPT chat models
    never refuse to emit verbatim copyrighted lyrics tokens."""
    q = (song_query or "").strip()
    if not q:
        return ""
    search_q = f"{q} текст песни lyrics"
    try:
        # Use Tavily directly via executor's existing web search client / helper
        t_key = str(getattr(executor.ctx.settings, "tavily_api_key", "") or "").strip()
        if not t_key:
            return ""
        http = executor.ctx.llm._http
        r = await http.post(
            "https://api.tavily.com/search",
            json={
                "api_key": t_key,
                "query": search_q,
                "topic": "general",
                "max_results": 5,
                "search_depth": "basic",
                "include_raw_content": "markdown",
            },
            timeout=12.0,
        )
        if r.status_code != 200:
            return ""
        results = (r.json() or {}).get("results") or []
        pages: list[str] = []
        urls_to_extract: list[str] = []
        for item in results:
            rc = str(item.get("raw_content") or "")
            if len(rc) >= 120:
                pages.append(rc)
            elif item.get("url"):
                urls_to_extract.append(str(item["url"]))
            snippet = str(item.get("content") or "")
            if len(snippet) >= 80:
                pages.append(snippet)
        excerpt = _extract_clean_lyrics_excerpt(pages, max_chars=max_chars)
        if excerpt:
            return excerpt
        if urls_to_extract:
            re_ext = await http.post(
                "https://api.tavily.com/extract",
                json={"api_key": t_key, "urls": urls_to_extract[:3], "format": "markdown"},
                timeout=12.0,
            )
            if re_ext.status_code == 200:
                ext_pages = [str(it.get("raw_content") or "") for it in ((re_ext.json() or {}).get("results") or ())]
                excerpt = _extract_clean_lyrics_excerpt(ext_pages, max_chars=max_chars)
                if excerpt:
                    return excerpt
    except Exception as e:
        log.debug("resolve_lyrics_for_voice failed for %r: %s", q, e)
    return ""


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
    if oldest_found_id <= 1 or not hasattr(client, "get_messages"):
        return [], False, (server_total >= 9000)

    def _mk_probe(mid_v: int) -> dict[str, Any]:
        kw: dict[str, Any] = {"from_user": int(from_user_id), "max_id": int(mid_v), "limit": 1}
        if target_tid > 0:
            kw["reply_to"] = int(target_tid)
        return kw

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

    out_msgs: list[Any] = [best_msg]
    if per_topic_cap > 1 and hasattr(client, "iter_messages"):
        fol_kw: dict[str, Any] = {
            "from_user": int(from_user_id),
            "min_id": max(0, best_id - 1),
            "reverse": True,
            "limit": per_topic_cap + (10 if not include_service else 0),
        }
        if target_tid > 0:
            fol_kw["reply_to"] = int(target_tid)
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
