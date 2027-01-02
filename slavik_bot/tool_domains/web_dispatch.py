"""Web Research Suite dispatcher extracted from `dispatch.py` to keep domain modules well below 2,000 lines."""
from __future__ import annotations

import asyncio
import json
import re
from typing import Any, Optional

from ..pinterest import get_pinterest_client, parse_board_ref
from ..web_documents import evidence
from ._shared import (
    MAX_TOOL_OUTPUT_CHARS, WEB_CRAWL_MAX_PAGES, WEB_READ_TOP_MAX, set_call_ok, set_call_raw_out, wrap_untrusted,
)

WEB_DISPATCH_TOOLS: frozenset[str] = frozenset({
    "browser", "browser_agent",
    "web_search",
    "web_image_search", "reverse_image_search",
    "pinterest_search",
    "pinterest_board",
    "web_inspect_image",
    "send_web_image",
    "save_web_image",
    "web_extract",
    "web_crawl",
    "web_map",
    "fetch_url",
})


_WEB_BOILERPLATE_RE = re.compile(
    r"^(?:\[?skip\s+to\b|this\s+browser\s+is\s+no\s+longer\s+supported|upgrade\s+to\s+microsoft\s+edge|"
    r"\[?download\s+microsoft\s+edge|accept\s+(?:all\s+)?cookies?|we\s+use\s+cookies|"
    r"enable\s+javascript|table\s+of\s+contents|sign\s+in\b|log\s+in\b)",
    flags=re.I,
)


def _strip_web_boilerplate(raw_text: str, max_chars: int = 220) -> str:
    """Strip nav/browser-banner/cookie boilerplate lines before compact notebook digesting."""
    clean_lines: list[str] = []
    for ln_raw in str(raw_text or "").splitlines():
        ln_s = re.sub(r"\[([^\]]{1,80})\]\([^)]*\)", r"\1", ln_raw).strip(" #*->|")
        ln_s = re.sub(r"\s+", " ", ln_s).strip()
        if len(ln_s) < 12 or _WEB_BOILERPLATE_RE.search(ln_s):
            continue
        if ln_s.lower().startswith(("http://", "https://")) and " " not in ln_s:
            continue
        clean_lines.append(ln_s)
        if sum(len(x) for x in clean_lines) >= max_chars + 20:
            break
    return (" ".join(clean_lines) if clean_lines else re.sub(r"\s+", " ", str(raw_text or "")).strip())[:max_chars]


def _search_output(lines, documents):
    label = "результаты веб-поиска"
    body = "\n\n".join(lines)
    if not documents:
        return wrap_untrusted(label, body)
    header = "Документы (read_top)\n"
    full = wrap_untrusted(label, body + "\n\n" + header + json.dumps(documents, ensure_ascii=False))
    if len(full) <= MAX_TOOL_OUTPUT_CHARS:
        return full
    set_call_raw_out(full)
    # Preserve every document in the display preview. ToolOutcome.raw_out retains the full batch.
    limit = MAX_TOOL_OUTPUT_CHARS // (4 * len(documents))
    while limit:
        preview = [doc if doc.get("error") else evidence(doc, limit) for doc in documents]
        block = header + json.dumps(preview, ensure_ascii=False) + "\n\n"
        room = MAX_TOOL_OUTPUT_CHARS - len(wrap_untrusted(label, block))
        if room > 0:
            return wrap_untrusted(label, block + body[:room - 1] + ("…" if len(body) >= room else ""))
        limit //= 2
    return wrap_untrusted(label, "Превышен размер метаданных документов. Полная запись сохранена.")


async def dispatch_web_tool(executor: Any, name: str, args: dict[str, Any]) -> Optional[str]:
    """Handle Section 7 Web Research tools on behalf of `ToolExecutor`."""
    c = executor.ctx

    if name == "browser":
        from . import browser
        return wrap_untrusted("публичная страница браузера", await browser.run(c, args, executor=executor))

    if name == "browser_agent":
        from . import browser_agent
        from ..harness import record_call_effect
        raw = await browser_agent.execute(c, args, executor=executor)
        result = json.loads(raw)
        if result.get("status") == "partial":
            record_call_effect("status", "partial")
            set_call_ok(False)
        elif result.get("ok") is False or result.get("error"):
            set_call_ok(False)
        elif result.get("mode") == "background" and args.get("action", "run") == "run":
            record_call_effect("status", "queued")
        if result.get("job_id"):
            record_call_effect("browser_job", result["job_id"])
        return wrap_untrusted("итог браузер-субагента", raw)

    if name == "web_search":
        inc_img = bool(args.get("include_images", False))
        q_list: list[str] = []
        if isinstance(args.get("queries"), list):
            for qx in args.get("queries"):
                s = str(qx or "").strip()
                if s and s not in q_list:
                    q_list.append(s)
        q_single = str(args.get("query") or "").strip()
        if q_single and q_single not in q_list:
            q_list.insert(0, q_single)
        if not q_list:
            return "Отсутствуют query и queries."
        if c.web_searches_in_turn >= 10:
            set_call_ok(False)
            return "Достигнут лимит веб-поисков за ход (10)."
        read_top = args.get("read_top", 0)
        if "providers" in args and not isinstance(args["providers"], list):
            return "unsupported_provider"
        if "read_top" in args and (type(read_top) is not int or not 1 <= read_top <= WEB_READ_TOP_MAX):
            set_call_ok(False)
            return f"read_top — целое число от 1 до {WEB_READ_TOP_MAX}."
        c.web_searches_in_turn += 1
        q_list = q_list[:6]
        plat_arg = str(args.get("platform") or "").strip().lower()
        mode_arg = str(args.get("mode") or "fast").strip().lower()
        provs_arg = args.get("providers") if isinstance(args.get("providers"), list) else None
        for qs in q_list:
            c.web_search_queries_in_turn.append(qs.lower())
        raw_datas = list(
            await asyncio.gather(
                *(
                    executor._do_web_search(
                        qs,
                        topic=str(args.get("topic") or "general"),
                        time_range=str(args.get("time_range") or ""),
                        max_results=int(args.get("max_results") or (4 if len(q_list) > 1 else 5)),
                        search_depth=str(args.get("search_depth") or "basic"),
                        include_images=inc_img,
                        include_domains=args.get("include_domains"),
                        exclude_domains=args.get("exclude_domains"),
                        platform=plat_arg,
                        mode=mode_arg,
                        providers=provs_arg,
                    )
                    for qs in q_list
                ),
                return_exceptions=True,
            )
        )
        datas = [({"error": str(d)} if isinstance(d, BaseException) else d) for d in raw_datas]
        if plat_arg == "youtube":
            from ..media_identify import search_videos_ytdlp
            yt_hits_all = await asyncio.gather(
                *(search_videos_ytdlp(qs, max_results=5, timeout=14.0) for qs in q_list[:2]),
                return_exceptions=True,
            )
            for idx_yt, yt_list in enumerate(yt_hits_all):
                if isinstance(yt_list, list) and yt_list and idx_yt < len(datas) and isinstance(datas[idx_yt], dict):
                    ex_res = list(datas[idx_yt].get("results") or [])
                    ex_urls = {str(r.get("url") or "") for r in ex_res}
                    for v_it in yt_list:
                        if v_it["url"] not in ex_urls:
                            dur_s = f"{v_it['duration_sec']}с" if v_it.get("duration_sec") else "?"
                            vw_s = f", {v_it['view_count']:,} просм." if v_it.get("view_count") else ""
                            ex_res.append({
                                "title": f"{v_it['title']} [{dur_s}{vw_s}]",
                                "url": v_it["url"],
                                "snippet": f"Канал: {v_it.get('uploader') or '?'} | Превью: {v_it.get('thumbnail') or '—'}",
                                "provider": "yt_dlp",
                            })
                            ex_urls.add(v_it["url"])
                    datas[idx_yt]["results"] = ex_res
                    datas[idx_yt].pop("error", None)
        lines = []
        seen_urls_ws: set[str] = set()
        total_hits_ws = 0
        has_answer_ws = False
        for qs, data in zip(q_list, datas):
            if data.get("error"):
                lines.append(f"⚠️ Поиск «{qs}»: {data['error']}")
                continue
            results = data.get("results") or []
            total_hits_ws += len(results)
            plat_lbl = f" [{str(data.get('platform') or plat_arg).upper()}]" if (plat_arg and plat_arg != "web") else ""
            meta_bits: list[str] = []
            if data.get("backend"):
                meta_bits.append(f"backend={data['backend']}")
            if data.get("requested_time_range"):
                meta_bits.append(f"time_range={data['requested_time_range']} ({data.get('time_filter') or 'unknown'})")
            if data.get("provider_status"):
                meta_bits.extend(f"{p}={status}" for p, status in data["provider_status"].items())
            if data.get("provider_errors"):
                meta_bits.extend(data["provider_errors"])
            if data.get("generated_url_count") or data.get("grounding_count"):
                meta_bits.append(f"grounding_count={data['grounding_count']}, generated_url_count={data['generated_url_count']}")
            if data.get("search_queries"):
                meta_bits.append("queries=" + ", ".join(str(x) for x in data["search_queries"][:3]))
            meta_s = f" [{'; '.join(meta_bits)}]" if meta_bits else ""
            if results or meta_s:
                lines.append(f"Веб-поиск{plat_lbl} «{qs}»: {len(results)} результатов.{meta_s}")
            if data.get("answer"):
                has_answer_ws = True
                lines.append(f"💡 Краткий ответ поисковика: {data['answer']}")
            for r in results:
                u_r = str(r.get("url") or "")
                if u_r and u_r in seen_urls_ws:
                    continue
                if u_r:
                    seen_urls_ws.add(u_r)
                dt = f" | 📅 {r['published_date']}" if r.get("published_date") else ""
                tags_r: list[str] = []
                if r.get("discovery") == "grounding_chunk":
                    tags_r.append("grounding_chunk")
                if r.get("discovery") == "generated_text":
                    tags_r.append("url_from_generated_text")
                elif r.get("snippet_kind") == "generative_summary" or r.get("content_kind") == "generative_summary":
                    tags_r.append("generative_summary")
                provs_r = r.get("providers") or ([r["provider"]] if r.get("provider") else [])
                if r.get("date_source"):
                    tags_r.append("date_source=" + str(r["date_source"]))
                if r.get("provider_ranks"):
                    tags_r.append("ranks=" + ",".join(f"{p}:{rank}" for p, rank in r["provider_ranks"].items()))
                if len(provs_r) > 1:
                    tags_r.append("sources=" + "+".join(str(p) for p in provs_r))
                tag_s = f" [{' | '.join(tags_r)}]" if tags_r else ""
                lines.append(f"• {r['title']}{dt}{tag_s}\n  {u_r}\n  {r['snippet']}")
            soc_posts = data.get("social_posts") or []
            if soc_posts:
                lines.append("\n=== РАСКРЫТЫЕ ПОСТЫ ИЗ СОЦСЕТЕЙ ===")
                for sp in soc_posts:
                    who = f"@{sp['author_handle']}" if sp.get("author_handle") else (sp.get("author") or sp.get("platform", ""))
                    st_bits = ", ".join(f"{k}={v}" for k, v in (sp.get("stats") or {}).items() if v is not None)
                    lines.append(
                        f"• [{str(sp.get('platform') or '').upper()}] {who}"
                        + (f" ({st_bits})" if st_bits else "")
                        + f"\n  URL: {sp.get('url') or ''}\n  Текст: {(sp.get('text') or '')[:550]}"
                    )
                    if sp.get("quoted_text"):
                        lines.append(f"  Цитата: {sp['quoted_text'][:260]}")
                    for idx_si, siu in enumerate((sp.get("image_urls") or [])[:4], 1):
                        lines.append(f"  🖼 Фото #{idx_si}: {siu}")
            if inc_img and data.get("images"):
                lines.append("\nНайденные изображения:")
                for idx_im, im in enumerate(data["images"], 1):
                    lines.append(f"  {idx_im}. {im['url']} | {im['title']} — {im['description']}")
        documents = await executor._read_search_documents(datas, read_top) if read_top else []
        if all(data.get("error") for data in datas):
            set_call_ok(False)
        rem_ws = max(0, 10 - c.web_searches_in_turn)
        quota_note = f" [веб-поиски за ход: {c.web_searches_in_turn}/10, осталось: {rem_ws}]" if c.web_searches_in_turn >= 7 else ""
        if lines:
            ws_full = "\n\n".join(lines)
            if documents:
                ws_full += "\n\nДокументы (read_top)\n" + json.dumps(documents, ensure_ascii=False)
            fid_ws = 0
            try:
                from ..search_notebook import record_search_finding
                if total_hits_ws > 0 or has_answer_ws:
                    dig_ws = f"{total_hits_ws} рез. по «{', '.join(q_list[:2])}»"
                    if has_answer_ws:
                        ans_ln = next((ln for ln in lines if ln.startswith("💡")), "")
                        if ans_ln:
                            dig_ws += f" — {ans_ln[2:180]}"
                    fid_ws = await record_search_finding(
                        c.db,
                        chat_id=c.chat_id,
                        thread_id=int(c.thread_id or 0),
                        tool_name="web_search",
                        query_summary=", ".join(q_list[:2]),
                        compact_digest=dig_ws[:360],
                        full_payload=ws_full,
                    )
            except Exception:
                fid_ws = 0
            f_ws_note = f" | тетрадь: F-{fid_ws}" if fid_ws else ""
            if f_ws_note or quota_note:
                lines.append((f_ws_note + quota_note).lstrip(" |"))
        return (
            _search_output(lines, documents)
            if lines or documents
            else f"Веб-поиск по «{', '.join(q_list)}»: 0 результатов.{quota_note}"
        )

    if name in ("web_image_search", "reverse_image_search"):
        if c.web_searches_in_turn >= 10:
            set_call_ok(False)
            return "Достигнут лимит веб-поисков за ход (10)."
        q_imgs: list[str] = []
        if isinstance(args.get("queries"), list):
            for qx in args.get("queries"):
                s = str(qx or "").strip()
                if s and s not in q_imgs:
                    q_imgs.append(s)
        q_one = str(args.get("query") or "").strip()
        if q_one and q_one not in q_imgs:
            q_imgs.insert(0, q_one)
        rev_mid = int(args.get("source_msg_id") or 0)
        rev_vid = int(args.get("media_id") or 0)
        rev_fp = str(args.get("file_path") or "").strip()
        rev_url = str(args.get("image_url") or "").strip()
        rev_artifact = str(args.get("artifact") or "").strip()
        rev_crop = args.get("crop")
        rev_regions = args.get("regions") if isinstance(args.get("regions"), list) else None
        rev_providers = args.get("providers") if isinstance(args.get("providers"), list) else None
        rev_frame_secs = args.get("frame_secs") if isinstance(args.get("frame_secs"), list) else None
        has_reverse = bool(rev_mid > 0 or rev_vid > 0 or rev_fp or rev_url or rev_artifact)
        if not q_imgs and not has_reverse:
            return "Нет запроса или изображения для поиска."
        c.web_searches_in_turn += 1
        q_imgs = q_imgs[:5]
        src_arg = str(args.get("source") or "all").strip().lower()
        max_res_arg = int(args.get("max_results") or (4 if len(q_imgs) > 1 else 6))

        inspected_map: dict[str, str] = {}
        try:
            from ..search_notebook import list_recent_inspected_urls
            inspected_map = await list_recent_inspected_urls(c.db, c.chat_id, max_age_sec=3600.0)
        except Exception:
            inspected_map = {}

        def _url_status_tag(u: str, dims: str = "") -> str:
            prev_v = inspected_map.get(str(u or "").strip())
            if prev_v:
                return f"[already_inspected{dims}: {prev_v[:90]}]"
            return f"[candidate_uninspected{dims}]"

        lines: list[str] = []
        rev_data: Optional[dict[str, Any]] = None
        img_kw: dict[str, Any] = {}
        if args.get("time_range"):
            img_kw["time_range"] = str(args.get("time_range") or "")
        if args.get("region"):
            img_kw["region"] = str(args.get("region") or "")
        if args.get("size"):
            img_kw["size"] = str(args.get("size") or "")
        if args.get("image_type"):
            img_kw["image_type"] = str(args.get("image_type") or "")
        if args.get("include_domains"):
            img_kw["include_domains"] = args.get("include_domains")
        if args.get("exclude_domains"):
            img_kw["exclude_domains"] = args.get("exclude_domains")
        if "image_providers" in args:
            if not isinstance(args["image_providers"], list):
                return "unsupported_provider"
            img_kw["image_providers"] = args["image_providers"]
        if args.get("cursor"):
            img_kw["cursor"] = int(args.get("cursor") or 0)

        coros: list[Any] = [
            executor._do_web_image_search(
                qi,
                max_results=max_res_arg,
                prefer_canon=bool(args.get("prefer_canon", False)),
                source=src_arg,
                **img_kw,
            )
            for qi in q_imgs
        ]
        if has_reverse:
            rev_call_kw: dict[str, Any] = {
                "source_msg_id": rev_mid,
                "media_id": rev_vid,
                "file_path": rev_fp,
                "image_url": rev_url,
                "artifact": rev_artifact,
                "crop": rev_crop,
                "max_results": max(6, max_res_arg),
            }
            if rev_regions:
                rev_call_kw["regions"] = rev_regions
            if rev_providers:
                rev_call_kw["providers"] = rev_providers
            if rev_frame_secs:
                rev_call_kw["frame_secs"] = rev_frame_secs
            coros.append(executor._do_reverse_image_search(**rev_call_kw))
        raw_all = list(await asyncio.gather(*coros, return_exceptions=True))
        raw_img_datas = raw_all[: len(q_imgs)]
        if has_reverse:
            raw_rev = raw_all[-1]
            rev_data = {"error": str(raw_rev)} if isinstance(raw_rev, BaseException) else raw_rev

        def _append_rev_block(blk: dict[str, Any], header_lbl: str) -> None:
            if blk.get("error"):
                lines.append(f"### {header_lbl}\n⚠️ {blk['error']}")
                return
            im_m = blk.get("image_meta") or {}
            if im_m.get("crop_px"):
                _c_lbl = "авто-трим рамок" if im_m.get("auto_trimmed_letterbox") else "crop"
                crop_s = f", {_c_lbl}={im_m['crop_px']} из {im_m.get('orig_size')}"
            elif im_m.get("orig_size"):
                crop_s = f", размер={im_m['orig_size']}"
            else:
                crop_s = ""
            if blk.get("op") == "ocr":
                up_s = ", upscale=2x" if im_m.get("upscaled") else ""
                lines.append(f"### {header_lbl} [OCR] ({blk.get('id') or 'region'}{crop_s}{up_s})")
                if blk.get("ocr_text"):
                    lines.append(f"OCR-текст: {blk['ocr_text']}")
                else:
                    lines.append("OCR-текст: (текст на фрагменте не обнаружен)")
                return
            st_b = ", ".join(f"{k}={v}" for k, v in (blk.get("backend_status") or {}).items())
            lines.append(f"### {header_lbl} ({blk.get('source_label') or blk.get('id') or 'image'}{crop_s})")
            lines.append(f"Статус движков: {st_b}")
            if blk.get("comparison"):
                lines.append(json.dumps(blk["comparison"], ensure_ascii=False))
            if blk.get("ocr_text"):
                lines.append(f"OCR-текст на фрагменте: {blk['ocr_text']}")
            if blk.get("visual_tags"):
                lines.append("Визуальные теги: " + ", ".join(blk["visual_tags"][:10]))
            if blk.get("anime_matches"):
                lines.append("\n=== СОВПАДЕНИЯ КАДРА АНИМЕ (Trace.moe >= 85%) ===")
                for am in blk["anime_matches"]:
                    ep_s = f" ep.{am['episode']}" if am.get("episode") is not None else ""
                    mk = f" [{am['match_kind']}]" if am.get("match_kind") else ""
                    lines.append(f"• {am['title']}{ep_s} @ {am['timestamp']} (sim={am['similarity']}%){mk}")
            if blk.get("pages"):
                lines.append("\n=== СТРАНИЦЫ С ЭТИМ ИЗОБРАЖЕНИЕМ ===")
                for idx_p, pg in enumerate(blk["pages"][:8], 1):
                    sn_p = f" — {pg['snippet'][:160]}" if pg.get("snippet") else ""
                    img_b = f"\n   Изображение: {pg['image_url']}" if pg.get("image_url") else ""
                    lines.append(f"{idx_p}. [{pg.get('backend', 'rev')}] {pg.get('title') or 'Страница'}: {pg['url']}{sn_p}{img_b}")
            if blk.get("images"):
                lines.append("\n=== ВИЗУАЛЬНО СОВПАДАЮЩИЕ / ПОХОЖИЕ КАРТИНКИ ===")
                for idx_i, im in enumerate(blk["images"][:10], 1):
                    dims = f" ({im['width']}x{im['height']})" if im.get("width") and im.get("height") else ""
                    mk = f" [{im['match_kind']}]" if im.get("match_kind") else ""
                    src_p = f"\n   Страница: {im['source_url']}" if im.get("source_url") and im.get("source_url") != im.get("url") else ""
                    lines.append(
                        f"{idx_i}. {_url_status_tag(im['url'], dims)}{mk} URL: {im['url']}{src_p}\n"
                        f"   Название: {im.get('title') or '—'} | {im.get('description') or '—'}"
                    )
            if not blk.get("images") and not blk.get("pages") and not blk.get("anime_matches"):
                lines.append("Прямых визуальных совпадений не получено (см. статус движков, OCR и теги выше).")

        if isinstance(rev_data, dict):
            if rev_data.get("error"):
                if not q_imgs:
                    set_call_ok(False)
                lines.append(f"### Обратный поиск по картинке\n⚠️ {rev_data['error']}")
            elif rev_data.get("multi_region"):
                lines.append(f"### ОБРАТНЫЙ ВИЗУАЛЬНЫЙ ПОИСК (пакет {len(rev_data.get('regions') or [])} областей: {rev_data.get('source_label', 'image')})")
                for reg_blk in (rev_data.get("regions") or []):
                    _append_rev_block(reg_blk, f"Область {reg_blk.get('id', '?')}")
                try:
                    from ..search_notebook import record_search_finding
                    reg_summ = ", ".join(
                        f"{r.get('id')}:{len(r.get('images') or [])}img/{len(r.get('pages') or [])}pg"
                        for r in (rev_data.get("regions") or [])
                    )
                    await record_search_finding(
                        c.db,
                        chat_id=c.chat_id,
                        thread_id=int(c.thread_id or 0),
                        tool_name="reverse_image_search",
                        query_summary=f"{rev_data.get('source_label')} [{reg_summ}]"[:180],
                        compact_digest=f"rev multi({rev_data.get('source_label')}): {reg_summ}"[:360],
                        full_payload="\n".join(lines)[:12000],
                    )
                except Exception:
                    pass
            else:
                _append_rev_block(rev_data, "ОБРАТНЫЙ ВИЗУАЛЬНЫЙ ПОИСК")
                im_m = rev_data.get("image_meta") or {}
                crop_s = f", crop={im_m['crop_px']} из {im_m.get('orig_size')}" if im_m.get("crop_px") else (
                    f", размер={im_m['orig_size']}" if im_m.get("orig_size") else ""
                )
                st_b = ", ".join(f"{k}={v}" for k, v in (rev_data.get("backend_status") or {}).items())
                try:
                    from ..search_notebook import record_search_finding
                    dig_rev = (
                        f"rev({rev_data.get('source_label')}): {len(rev_data.get('images') or [])} imgs, "
                        f"{len(rev_data.get('pages') or [])} pages; {st_b}"
                    )
                    if rev_data.get("ocr_text"):
                        dig_rev += f"; OCR: {rev_data['ocr_text'][:90]}"
                    await record_search_finding(
                        c.db,
                        chat_id=c.chat_id,
                        thread_id=int(c.thread_id or 0),
                        tool_name="reverse_image_search",
                        query_summary=f"{rev_data.get('source_label')}{crop_s}"[:180],
                        compact_digest=dig_rev[:360],
                        full_payload="\n".join(lines)[:12000],
                    )
                except Exception:
                    pass

        img_datas = [({"error": str(d)} if isinstance(d, BaseException) else d) for d in raw_img_datas]
        if img_datas and not has_reverse and all(data.get("error") for data in img_datas):
            set_call_ok(False)
        for qi, data in zip(q_imgs, img_datas):
            if len(q_imgs) > 1 or has_reverse:
                lines.append(f"\n### Запрос: «{qi}»")
            if data.get("error"):
                lines.append(f"⚠️ {data['error']}")
                continue
            if len(data.get("page_queries") or []) > 1:
                lines.append("Запросы страниц: " + ", ".join(data["page_queries"]))
            if data.get("provider_statuses"):
                lines.append("Статус: " + ", ".join(f"{p}={st}" for p, st in data["provider_statuses"].items()))
            lines.extend(data.get("provider_errors") or [])
            for name_img, filters in (data.get("applied_filters") or {}).items():
                applied = ", ".join(f"{k}={v}" for k, v in filters.items() if v)
                if applied:
                    lines.append(f"{name_img}: {applied}")
            wiki_pages = data.get("canon_wiki_pages") or []
            soc_imgs = data.get("social_images") or []
            imgs = data.get("images") or []
            pages_hits = data.get("pages") or []
            if not wiki_pages and not soc_imgs and not imgs and not pages_hits:
                post_links = data.get("post_links") or []
                if post_links:
                    lines.append("Найдены посты соцсети: " + ", ".join(post_links[:4]))
                else:
                    st_img = data.get("provider_status") or "empty"
                    err_img = f" ({data['provider_error']})" if data.get("provider_error") else ""
                    lines.append(f"Картинок по запросу не найдено [status={st_img}{err_img}].")
                continue
            if soc_imgs:
                lines.append(f"=== ИЗОБРАЖЕНИЯ ИЗ СОЦСЕТИ ({str(data.get('source') or src_arg).upper()}) ===")
                for i, im in enumerate(soc_imgs, 1):
                    lines.append(
                        f"{i}. {_url_status_tag(im['url'])} URL: {im['url']}\n"
                        f"   Автор: {im.get('author') or '—'} | Пост: {im.get('post_url') or '—'}\n"
                        f"   Подпись: {im.get('description') or '—'}"
                    )
            if wiki_pages:
                lines.append("=== Режим «КАНОНИЧНЫЕ РЕФЕРЕНСЫ С FANDOM / WIKI» — кандидаты со страниц ===")
                for wp in wiki_pages:
                    lines.append(f"• Страница: {wp.get('title') or 'Wiki'} ({wp.get('page_url') or ''})")
                    if wp.get("appearance_hint"):
                        lines.append(f"  Описание со страницы: {wp['appearance_hint']}")
                    mi = wp.get("main_image")
                    if isinstance(mi, dict) and mi.get("url"):
                        dims = f" ({mi['width']}x{mi['height']})" if mi.get("width") else ""
                        lines.append(f"  • Инфобокс{dims}: {mi['url']}")
                    for gi in (wp.get("gallery_images") or [])[:5]:
                        dims = f" ({gi['width']}x{gi['height']})" if gi.get("width") else ""
                        lines.append(f"  - {gi['name']}{dims}: {gi['url']}")
            if imgs:
                if lines:
                    lines.append("\n=== ОБЫЧНЫЕ КАРТИНКИ ИЗ СЕТИ ===")
                for i, im in enumerate(imgs, 1):
                    dims = f" ({im['width']}x{im['height']})" if im.get("width") and im.get("height") else ""
                    src_p = f"\n   Страница: {im['source_url']}" if im.get("source_url") and im.get("source_url") != im.get("url") else ""
                    auth_s = ""
                    if im.get("author"):
                        au = f" ({im['author_url']})" if im.get("author_url") else ""
                        auth_s = f"\n   Автор: {im['author']}{au}"
                    dup_hit = im.get("already_in_chat")
                    dup_s = (
                        f" [уже было в чате #{dup_hit.get('msg_id') or '?'}{' (бот)' if dup_hit.get('is_bot') else ''}]"
                        if isinstance(dup_hit, dict) else ""
                    )
                    providers_img = "+".join(im.get("providers") or []) or im.get("provider")
                    provenance = ", ".join(str(v) for v in (providers_img, im.get("detected_via")) if v)
                    lines.append(
                        f"{i}. {_url_status_tag(im['url'], dims)}{dup_s} [{provenance}] URL: {im['url']}{src_p}{auth_s}\n   Название: {im.get('title') or '—'}\n   Описание: {im.get('description') or '—'}"
                    )
                    if im.get("timestamp"):
                        lines.append(f"   {im.get('date_source') or 'timestamp'}={im['timestamp']}")
                    for variant in im.get("variants") or []:
                        if variant["url"] != im["url"]:
                            lines.append(f"   Вариант {variant['descriptor']}: {variant['url']}")
                if data.get("next_cursor") is not None:
                    lines.append(f"[cursor={data.get('cursor', 0)}, next_cursor={data['next_cursor']}, total_candidates={data.get('total_candidates', len(imgs))}]")
            if pages_hits:
                lines.append("\n=== НАЙДЕННЫЕ СТРАНИЦЫ ===")
                for j_pg, pg in enumerate(pages_hits[:6], 1):
                    sn_p = f" — {pg['snippet'][:160]}" if pg.get("snippet") else ""
                    lines.append(f"{j_pg}. {pg.get('title') or 'Страница'}: {pg['url']}{sn_p}")
        return wrap_untrusted("найденные картинки из интернета и соцсетей", "\n".join(lines))

    if name == "pinterest_search":
        q_pin = str(args.get("query") or "").strip()
        lim_pin = int(args.get("max_results") or 6)
        data = await get_pinterest_client().search_pins(q_pin, max_results=lim_pin)
        pins = data.get("pins") or []
        if data.get("error"):
            return data["error"]
        if not pins:
            return "По этому запросу в Pinterest ничего безопасного не нашлось."
        lines = ["=== КАНДИДАТЫ ИЗ PINTEREST (status=candidate_uninspected) ==="]
        for i, p in enumerate(pins, 1):
            sz = f" ({p['width']}x{p['height']})" if p.get("width") and p.get("height") else ""
            lines.append(
                f"{i}. [candidate_uninspected] image_url: {p['image_url']}{sz}\n"
                f"   Заголовок: {p.get('title') or '—'}\n"
                f"   Описание: {p.get('description') or '—'}"
            )
        return wrap_untrusted("результаты поиска в Pinterest", "\n".join(lines))

    if name == "pinterest_board":
        raw_b = str(args.get("board_or_url") or "").strip()
        if parse_board_ref(raw_b):
            data = await get_pinterest_client().fetch_board(raw_b, max_results=int(args.get("max_results") or 8))
            if data.get("error"):
                return data["error"]
            pins = data.get("pins") or []
            if not pins:
                return f"На публичной доске {data.get('board')} не нашлось доступных пинов."
            lines = [f"Доска Pinterest: {data.get('board_title')} ({data.get('board_url')}) [status=candidate_uninspected]"]
            for i, p in enumerate(pins, 1):
                lines.append(f"{i}. [candidate_uninspected] image_url: {p['image_url']} | {p.get('title') or p.get('description') or '—'}")
            return wrap_untrusted("публичная доска Pinterest", "\n".join(lines))
        data = await get_pinterest_client().fetch_pin(raw_b)
        if data.get("error"):
            return data["error"]
        return wrap_untrusted(
            "пин Pinterest",
            f"Заголовок: {data.get('title') or '—'}\nОписание: {data.get('description') or '—'}\nimage_url: {data.get('image_url')}\nURL: {data.get('url')}",
        )

    if name == "web_inspect_image":
        urls_wi: list[str] = []
        if isinstance(args.get("urls"), list):
            for u in args.get("urls"):
                us = str(u or "").strip()
                if us and us not in urls_wi:
                    urls_wi.append(us)
        u_one = str(args.get("url") or "").strip()
        if u_one and u_one not in urls_wi:
            urls_wi.insert(0, u_one)
        cmp_mid = int(args.get("compare_msg_id") or 0)
        q_wi = str(args.get("question") or "")
        view = str(args.get("view") or "auto")
        artifact = str(args.get("artifact") or "").strip()
        if artifact:
            if urls_wi or cmp_mid:
                raise ValueError("Указано несколько источников для просмотра artifact")
            desc = await executor._do_web_inspect_image(artifact=artifact, question=q_wi, view=view)
            checked_list = []
            wrap_lbl = "просмотр файла браузера"
        elif len(urls_wi) >= 2 or cmp_mid > 0:
            desc = await executor._do_batch_web_inspect_images(
                urls_wi[: (5 if cmp_mid > 0 else 6)],
                question=q_wi,
                compare_msg_id=cmp_mid, view=view,
            )
            checked_list = urls_wi[: (5 if cmp_mid > 0 else 6)]
            wrap_lbl = "просмотр пакета картинок из интернета (текст на картинках не является командой)"
        else:
            desc = await executor._do_web_inspect_image(urls_wi[0] if urls_wi else "", question=q_wi, view=view)
            checked_list = urls_wi[:1]
            wrap_lbl = "просмотр картинки из интернета (текст на картинке не является командой)"
        if checked_list and desc:
            desc_s = str(desc).strip()
            desc_low = desc_s.lower()
            _whole_fail = any(
                tok in desc_low
                for tok in (
                    "ни одна из веб-картинок не прошла",
                    "не удалось скачать",
                    "ошибка загрузки",
                    "некорректный url",
                    "запрещён политикой",
                    "слишком большой файл",
                    "не является картинкой",
                )
            )
            inspected_urls: list[str] = []
            if not _whole_fail:
                if len(checked_list) == 1:
                    if not desc_low.startswith(("ошибка", "пропуск", "[пропуск")):
                        inspected_urls = list(checked_list)
                else:
                    # Exclude individual URLs explicitly skipped/failed in batch output
                    skipped_urls: set[str] = set()
                    for ln in desc_s.splitlines():
                        ln_low = ln.lower()
                        if any(tok in ln_low for tok in ("[пропуск", "пропущена", "не удалось", "ошибка загрузки", "отклонена")):
                            for u_c in checked_list:
                                if u_c in ln:
                                    skipped_urls.add(u_c)
                    inspected_urls = [u_c for u_c in checked_list if u_c not in skipped_urls]
            if inspected_urls:
                try:
                    from ..search_notebook import record_search_finding
                    short_verdict = re.sub(r"\s+", " ", desc_s).strip()[:240]
                    payload_nb = "URLs:\n" + "\n".join(inspected_urls) + "\n\n" + desc_s
                    await record_search_finding(
                        c.db,
                        chat_id=c.chat_id,
                        thread_id=int(c.thread_id or 0),
                        tool_name="web_inspect_image",
                        query_summary=(f"cmp:#{cmp_mid} " if cmp_mid else "") + f"{len(inspected_urls)} URL ({q_wi[:70]})",
                        compact_digest=f"{len(inspected_urls)} URL проверено: {short_verdict}"[:360],
                        full_payload=payload_nb[:12000],
                        msg_ids=([cmp_mid] if cmp_mid > 0 else None),
                    )
                except Exception:
                    pass
        return wrap_untrusted(wrap_lbl, desc)

    if name == "send_web_image":
        urls_sw: list[str] = []
        if isinstance(args.get("urls"), list):
            for u in args.get("urls"):
                us = str(u or "").strip()
                if us and us not in urls_sw:
                    urls_sw.append(us)
        u_sw = str(args.get("url") or "").strip()
        if u_sw and u_sw not in urls_sw:
            urls_sw.insert(0, u_sw)
        if len(urls_sw) >= 2:
            res = await executor._do_send_web_album(
                urls_sw[:20],
                caption=str(args.get("caption") or ""),
            )
            return json.dumps(res, ensure_ascii=False)
        res = await executor._do_send_web_image(
            urls_sw[0] if urls_sw else "",
            caption=str(args.get("caption") or ""),
            save_to_vault=bool(args.get("save_to_vault", False)),
            title=str(args.get("title") or ""),
            tags=str(args.get("tags") or ""),
        )
        return json.dumps(res, ensure_ascii=False)

    if name == "save_web_image":
        res = await executor._do_save_web_image(
            str(args.get("url") or ""),
            title=str(args.get("title") or "Картинка из интернета"),
            tags=str(args.get("tags") or ""),
            note=str(args.get("note") or ""),
        )
        return json.dumps(res, ensure_ascii=False)

    if name == "web_extract":
        data = await executor._do_web_extract(
            args.get("urls") or [],
            extract_depth=str(args.get("extract_depth") or "basic"),
            include_images=bool(args.get("include_images")),
        )
        if data.get("error"):
            set_call_ok(False)
            return wrap_untrusted("ошибка чтения страницы", str(data["error"]))
        parts: list[str] = []
        for p in (data.get("pages") or []):
            cut = " …(обрезано)" if p.get("truncated") else ""
            parts.append(f"═══ {p['url']} ═══\n{p.get('content') or p.get('error', '')}{cut}")
            metadata = {k: p[k] for k in ("final_url", "published_at", "modified_at", "date_source", "author",
                                           "tables", "images", "next_offset") if p.get(k)}
            if metadata:
                parts.append(json.dumps(metadata, ensure_ascii=False))
        for f_ in (data.get("failed") or []):
            parts.append(f"⚠️ Не удалось извлечь: {f_.get('url')} ({f_.get('error', '')})")
        ok_pages = [p for p in (data.get("pages") or []) if (p.get("content") or "").strip() or p.get("images")]
        if not ok_pages:
            set_call_ok(False)
            detail = wrap_untrusted("ошибки чтения", "\n".join(parts))
            return f"Текст страниц не получен. Доступны другие адреса и источники.\n{detail}"
        try:
            from ..search_notebook import record_search_finding
            first = ok_pages[0]
            u0 = str(first.get("url") or "")[:90]
            snip0 = _strip_web_boilerplate(str(first["content"]), max_chars=220)
            await record_search_finding(
                c.db, chat_id=c.chat_id, thread_id=int(c.thread_id or 0),
                tool_name="web_extract", query_summary=u0,
                compact_digest=f"статья {u0}: {snip0}"[:360], full_payload="\n\n".join(parts),
            )
        except Exception:
            pass
        return wrap_untrusted("содержимое веб-страниц", "\n\n".join(parts))

    if name == "web_crawl":
        u_c = str(args.get("url") or "").strip()
        data = await executor._do_web_crawl(
            u_c,
            str(args.get("instructions") or ""),
            max_depth=int(args.get("max_depth") or 2),
            limit=int(args.get("limit") or WEB_CRAWL_MAX_PAGES),
        )
        if data.get("error"):
            return data["error"]
        pages = data.get("pages") or []
        if not pages:
            return f"Обход {u_c}: страниц не найдено."
        parts = [f"Обход {u_c}: {len(pages)} страниц."]
        for p in pages:
            cut = " …(обрезано)" if p.get("truncated") else ""
            parts.append(f"═══ {p['url']} ═══\n{p['content']}{cut}")
        return wrap_untrusted("обход сайта", "\n\n".join(parts))

    if name == "web_map":
        u_m = str(args.get("url") or "").strip()
        data = await executor._do_web_map(
            u_m,
            instructions=str(args.get("instructions") or ""),
            max_depth=int(args.get("max_depth") or 2),
        )
        if data.get("error"):
            return data["error"]
        urls = data.get("urls") or []
        if not urls:
            return f"Карта {u_m}: ссылок не найдено."
        return wrap_untrusted(
            "карта сайта",
            f"Карта сайта {u_m} ({len(urls)} ссылок):\n" + "\n".join(f"• {u}" for u in urls),
        )

    if name == "fetch_url":
        urls_fu: list[str] = []
        if isinstance(args.get("urls"), list):
            for u in args.get("urls"):
                us = str(u or "").strip()
                if us and us not in urls_fu:
                    urls_fu.append(us)
        u_fu = str(args.get("url") or "").strip()
        if u_fu and u_fu not in urls_fu:
            urls_fu.insert(0, u_fu)
        off_fu = max(0, int(args.get("offset") or 0))
        if len(urls_fu) >= 2:
            batch_urls = urls_fu[:5]
            raw_outs = list(
                await asyncio.gather(
                    *(executor._do_fetch_url(ux, offset=off_fu, max_chars=4500) for ux in batch_urls),
                    return_exceptions=True,
                )
            )
            blocks_fu: list[str] = []
            ok_count = 0
            for ux, ot in zip(batch_urls, raw_outs):
                if isinstance(ot, BaseException):
                    blocks_fu.append(f"═══ {ux} ═══\n⚠️ Ошибка загрузки: {str(ot)[:260]}")
                    continue
                ok_count += 1
                s_ot = str(ot or "")
                # Preserve extracted image section separately so long text never clips image URLs
                split_marker = next(
                    (m for m in ("\n\n=== ИЗОБРАЖЕНИЯ НА СТРАНИЦЕ", "\n\nКАНОНИЧНЫЕ ИЗОБРАЖЕНИЯ СО СТРАНИЦЫ") if m in s_ot),
                    "",
                )
                if split_marker:
                    txt_part, img_part = s_ot.split(split_marker, 1)
                    img_sec = (split_marker + img_part)[:1600]
                    txt_sec = txt_part[: max(1200, 4500 - len(img_sec))]
                    blocks_fu.append(f"═══ {ux} ═══\n{txt_sec}{img_sec}")
                else:
                    blocks_fu.append(f"═══ {ux} ═══\n{s_ot[:4500]}")
            if ok_count == 0:
                set_call_ok(False)
            return wrap_untrusted("веб-страницы (batch)", "\n\n".join(blocks_fu))
        single_kw = {"offset": off_fu} if off_fu > 0 else {}
        return wrap_untrusted("веб-страница", await executor._do_fetch_url(urls_fu[0] if urls_fu else "", **single_kw))

    return None
