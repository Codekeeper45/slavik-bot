"""Ref Engine 2.0 — Verified Visual Reference & On-Image Text Search (v5.5+).

Eliminates the 4 blind spots of naive text-only reference search:
  1. Separates `caption_text` (Telegram post caption) vs `ocr_text` (pixels ON image) vs `visual_desc`
  2. Visual Entity Registry (`community_oc` vs `public_canon` vs `real_person`) with `anchor_media_ids`,
     `must_have` traits, and `not_to_confuse_with` anti-confusion guards (+ web canon check)
  3. 1-call Contact-Sheet Pixel Judge (stitches up to 6 candidates into numbered [1..6] grid and
     verifies real pixels via Vision: EXACT_MATCH | WRONG_CHARACTER | FANART_OR_GENDERBEND | CAPTION_ONLY_TRAP)
  4. Honest `strict` vs `creative` contract (zero silent substitutions when no exact pixel match exists!)
"""
from __future__ import annotations

import asyncio
import io
import json
import logging
import re
import shutil
import time
from pathlib import Path
from typing import Any, Optional, Sequence

from PIL import Image, ImageDraw, ImageOps

from .memory_engine.engine import _fts_content_terms, _scope_token

log = logging.getLogger("slavik.ref_engine")


def _norm_txt(s: str) -> str:
    return re.sub(r"[^a-zA-Zа-яА-ЯёЁ0-9]+", " ", (s or "").lower().replace("ё", "е")).strip()


def _text_overlap_ratio(needle: str, haystack: str) -> float:
    ntoks = [t for t in _norm_txt(needle).split() if len(t) >= 2]
    if not ntoks:
        return 0.0
    hnorm = _norm_txt(haystack)
    if not hnorm:
        return 0.0
    if _norm_txt(needle) in hnorm:
        return 1.0
    hits = sum(1 for t in ntoks if t in hnorm)
    return hits / float(len(ntoks))


async def extract_ocr_text_local(img_bytes: bytes, *, lang: str = "rus+eng", timeout: float = 6.0) -> str:
    """Fast local Tesseract OCR directly from image bytes (PNG/JPG/WebP) — 0 LLM cost, ~0.15s."""
    if not img_bytes or not shutil.which("tesseract"):
        return ""
    try:
        def _prep_png(raw: bytes) -> bytes:
            with Image.open(io.BytesIO(raw)) as im:
                # Upscale small stickers slightly & composite alpha on white for sharper OCR
                if im.mode in ("RGBA", "LA") or ("transparency" in im.info):
                    rgba = im.convert("RGBA")
                    bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
                    im_rgb = Image.alpha_composite(bg, rgba).convert("RGB")
                else:
                    im_rgb = im.convert("RGB")
                if max(im_rgb.size) < 640:
                    scale = 2
                    im_rgb = im_rgb.resize((im_rgb.width * scale, im_rgb.height * scale), Image.LANCZOS)
                buf = io.BytesIO()
                im_rgb.save(buf, format="PNG")
                return buf.getvalue()

        png_bytes = await asyncio.to_thread(_prep_png, img_bytes)
        proc = await asyncio.create_subprocess_exec(
            "tesseract", "stdin", "stdout", "-l", lang, "--psm", "6",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, _err = await asyncio.wait_for(proc.communicate(png_bytes), timeout=timeout)
        txt = out.decode("utf-8", errors="ignore")
        return re.sub(r"\s+", " ", txt).strip()[:1200]
    except Exception as e:
        log.debug("Local tesseract OCR skipped: %s", e)
        return ""


def build_contact_sheet_bytes(
    images: Sequence[bytes],
    *,
    cols: int = 3,
    thumb_size: int = 380,
) -> tuple[bytes, list[int]]:
    """Stitch up to 6 image byte blobs into a numbered [1..N] JPEG contact sheet (~5ms)."""
    loaded: list[tuple[int, Image.Image]] = []
    valid_indices: list[int] = []
    for idx, raw in enumerate(list(images)[:6], 1):
        if not raw:
            continue
        try:
            with Image.open(io.BytesIO(raw)) as im:
                if im.mode in ("RGBA", "LA"):
                    rgba = im.convert("RGBA")
                    bg = Image.new("RGBA", rgba.size, (32, 34, 40, 255))
                    rgb = Image.alpha_composite(bg, rgba).convert("RGB")
                else:
                    rgb = im.convert("RGB")
                rgb = ImageOps.contain(rgb, (thumb_size, thumb_size))
                loaded.append((idx, rgb))
                valid_indices.append(idx)
        except Exception:
            continue
    if not loaded:
        return b"", []
    c = max(1, min(cols, len(loaded)))
    r = (len(loaded) + c - 1) // c
    cell = thumb_size + 28
    sheet = Image.new("RGB", (c * cell, r * cell), (22, 24, 30))
    draw = ImageDraw.Draw(sheet)
    for pos, (num, im) in enumerate(loaded):
        ox = (pos % c) * cell
        oy = (pos // c) * cell
        gx = ox + (cell - im.width) // 2
        gy = oy + (cell - im.height) // 2
        sheet.paste(im, (gx, gy))
        draw.rectangle([(ox + 6, oy + 6), (ox + 54, oy + 32)], fill=(255, 215, 0))
        draw.text((ox + 16, oy + 12), f"[{num}]", fill=(0, 0, 0))
    buf = io.BytesIO()
    sheet.save(buf, format="JPEG", quality=88)
    return buf.getvalue(), valid_indices


def _ru_stem(word: str) -> str:
    w = _norm_txt(word)
    if len(w) >= 5:
        return re.sub(r"(?:ами|ями|ому|ему|ого|его|ыми|ими|ах|ях|ом|ем|ой|ей|ую|юю|ов|ев|ей|а|я|у|ю|ы|и|е|о|ь|й)$", "", w) or w[:4]
    if len(w) >= 4:
        return re.sub(r"[аяуюыиеоьй]$", "", w) or w[:3]
    if len(w) == 3 and w[-1] in "аяуюыиеоьй":
        return w[:-1]
    return w


def _entity_name_matches_query(name: str, q_words: list[str], qnorm: str) -> bool:
    nn = _norm_txt(name)
    if not nn:
        return False
    if nn in qnorm:
        return True
    parts = nn.split()
    if len(parts) == 1:
        st = _ru_stem(parts[0])
        if len(st) >= 2:
            return any(qw.startswith(st) and abs(len(qw) - len(parts[0])) <= 3 for qw in q_words)
    return False


class RefEngine:
    """Verified Visual Reference & On-Image Text Search Engine."""

    def __init__(self, db: Any, llm: Any, memory_engine: Any = None) -> None:
        self.db = db
        self.llm = llm
        self.memory_engine = memory_engine

    async def _ensure_schema(self) -> None:
        if self.memory_engine is not None:
            await self.memory_engine.ensure_schema()

    # ==========================================================================
    # 1. Visual Entity Registry (community_oc vs public_canon vs real_person)
    # ==========================================================================

    async def upsert_visual_entity(
        self,
        *,
        chat_id: int,
        slug: str,
        name: str,
        aliases: str = "",
        namespace: str = "community_oc",
        anchor_media_ids: Sequence[int] = (),
        must_have: str = "",
        not_to_confuse_with: str = "",
        canon_source_url: str = "",
    ) -> dict[str, Any]:
        await self._ensure_schema()
        ns = namespace if namespace in ("community_oc", "public_canon", "real_person") else "community_oc"
        clean_slug = re.sub(r"[^a-zA-Z0-9_-]", "_", (slug or name).strip().lower())[:64]
        anchors_json = json.dumps([int(x) for x in anchor_media_ids if int(x) > 0])
        now = time.time()
        async with self.db._write_lock:
            await self.db.conn.execute(
                """INSERT INTO visual_entities(
                     chat_id, slug, name, aliases, namespace, anchor_media_ids,
                     must_have, not_to_confuse_with, canon_source_url, updated_at
                   ) VALUES(?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(chat_id, slug) DO UPDATE SET
                     name=excluded.name, aliases=excluded.aliases, namespace=excluded.namespace,
                     anchor_media_ids=excluded.anchor_media_ids, must_have=excluded.must_have,
                     not_to_confuse_with=excluded.not_to_confuse_with,
                     canon_source_url=excluded.canon_source_url, updated_at=excluded.updated_at""",
                (int(chat_id), clean_slug, name.strip()[:80], aliases.strip()[:240], ns, anchors_json,
                 must_have.strip()[:500], not_to_confuse_with.strip()[:500], canon_source_url.strip()[:300], now),
            )
            await self.db.conn.commit()
        return {"ok": True, "chat_id": int(chat_id), "slug": clean_slug, "namespace": ns}

    async def list_visual_entities(self, chat_id: int, *, include_federated: bool = True) -> list[dict[str, Any]]:
        await self._ensure_schema()
        cid = int(chat_id)
        peer_ids: list[int] = []
        if include_federated and self.memory_engine is not None and cid < 0:
            try:
                peers = await self.memory_engine.get_federated_peers(cid)
                peer_ids = [int(p["chat_id"]) for p in peers]
            except Exception:
                peer_ids = []
        scopes = [0, cid, *peer_ids]
        ph = ",".join("?" for _ in scopes)
        cur = await self.db.conn.execute(
            f"SELECT * FROM visual_entities WHERE chat_id IN ({ph}) ORDER BY CASE WHEN chat_id = ? THEN 0 WHEN chat_id = 0 THEN 2 ELSE 1 END, name ASC",
            (*scopes, cid),
        )
        out = []
        seen_slugs: set[str] = set()
        for r in await cur.fetchall():
            d = dict(r)
            sl = str(d.get("slug") or "")
            # Local chat visual entity card takes strict precedence over federated sibling cards
            if sl in seen_slugs and int(d.get("chat_id") or 0) != cid:
                continue
            seen_slugs.add(sl)
            d["is_federated"] = int(d.get("chat_id") or 0) not in (0, cid)
            try:
                d["anchor_media_ids"] = json.loads(d.get("anchor_media_ids") or "[]")
            except Exception:
                d["anchor_media_ids"] = []
            out.append(d)
        return out

    async def delete_visual_entity(self, chat_id: int, slug: str) -> None:
        await self._ensure_schema()
        async with self.db._write_lock:
            await self.db.conn.execute(
                "DELETE FROM visual_entities WHERE chat_id = ? AND slug = ?",
                (int(chat_id), str(slug)),
            )
            await self.db.conn.commit()

    async def resolve_visual_entity(
        self, chat_id: int, query: str, *, prefer_canon: bool = False
    ) -> Optional[dict[str, Any]]:
        """Match a query against registered Visual Entities (case-inflection aware for Russian),
        respecting community_oc vs public_canon."""
        entities = await self.list_visual_entities(chat_id)
        qnorm = _norm_txt(query)
        if not qnorm:
            return None
        q_words = qnorm.split()
        matches: list[tuple[int, dict[str, Any]]] = []
        for ent in entities:
            names = [ent["name"], ent["slug"]] + [a.strip() for a in str(ent.get("aliases") or "").split(",") if a.strip()]
            matched = any(_entity_name_matches_query(n, q_words, qnorm) for n in names)
            if not matched:
                continue
            prio = 0
            if prefer_canon and ent["namespace"] == "public_canon":
                prio += 10
            elif not prefer_canon and ent["namespace"] == "community_oc" and int(ent["chat_id"]) == int(chat_id):
                prio += 10
            matches.append((prio, ent))
        if not matches:
            return None
        matches.sort(key=lambda x: -x[0])
        return matches[0][1]

    # ==========================================================================
    # 2. Separated Media Indexing (caption_text vs ocr_text ON PIXELS vs visual_desc)
    # ==========================================================================

    async def index_media_record(
        self,
        *,
        chat_id: int,
        source_kind: str,
        source_ref: str,
        media_kind: str = "photo",
        file_path: str = "",
        caption_text: str = "",
        ocr_text: Optional[str] = None,
        visual_desc: str = "",
        img_bytes: Optional[bytes] = None,
    ) -> dict[str, Any]:
        """Store & FTS-index caption_text, ocr_text (pixels!), and visual_desc as 3 strictly separate fields."""
        await self._ensure_schema()
        if ocr_text is None:
            raw = img_bytes
            if raw is None and file_path and Path(file_path).is_file():
                try:
                    raw = Path(file_path).read_bytes()
                except Exception:
                    raw = None
            ocr_text = await extract_ocr_text_local(raw) if raw else ""
        now = time.time()
        cid = int(chat_id)
        sk = str(source_kind)[:24]
        sr = str(source_ref)[:80]
        async with self.db._write_lock:
            await self.db.conn.execute(
                """INSERT INTO media_ocr_index(
                     chat_id, source_kind, source_ref, media_kind, file_path,
                     caption_text, ocr_text, visual_desc, updated_at
                   ) VALUES(?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(chat_id, source_kind, source_ref) DO UPDATE SET
                     media_kind=excluded.media_kind, file_path=excluded.file_path,
                     caption_text=excluded.caption_text, ocr_text=excluded.ocr_text,
                     visual_desc=excluded.visual_desc, updated_at=excluded.updated_at""",
                (cid, sk, sr, str(media_kind)[:24], str(file_path)[:300],
                 caption_text[:800], (ocr_text or "")[:1200], visual_desc[:800], now),
            )
            await self.db.conn.execute(
                "DELETE FROM media_ocr_fts WHERE scope = ? AND source_kind = ? AND source_ref = ?",
                (_scope_token(cid), sk, sr),
            )
            await self.db.conn.execute(
                "INSERT INTO media_ocr_fts(scope, caption_text, ocr_text, visual_desc, source_kind, source_ref) VALUES(?,?,?,?,?,?)",
                (_scope_token(cid), caption_text[:800], (ocr_text or "")[:1200], visual_desc[:800], sk, sr),
            )
            await self.db.conn.commit()
        return {"ok": True, "source_kind": sk, "source_ref": sr, "ocr_text": ocr_text or ""}

    async def search_media_by_field(
        self,
        *,
        chat_id: int,
        query: str,
        field: str = "ocr_text",  # ocr_text | caption_text | visual_desc
        media_kind: str = "all",
        limit: int = 12,
    ) -> list[dict[str, Any]]:
        """Field-strict FTS5 search: searching `field='ocr_text'` NEVER matches caption-only decoys!"""
        await self._ensure_schema()
        if field not in ("ocr_text", "caption_text", "visual_desc"):
            field = "ocr_text"
        terms = _fts_content_terms(query, max_terms=8)
        if not terms:
            return []
        or_expr = " OR ".join(f'{field}:"{t}"*' for t in terms)
        match_q = f"scope:{_scope_token(chat_id)} AND ({or_expr})"
        cur = await self.db.conn.execute(
            """SELECT idx.*
               FROM media_ocr_fts f
               JOIN media_ocr_index idx
                 ON idx.chat_id = ? AND idx.source_kind = f.source_kind AND idx.source_ref = f.source_ref
               WHERE media_ocr_fts MATCH ?
               ORDER BY bm25(media_ocr_fts)
               LIMIT ?""",
            (int(chat_id), match_q, max(1, min(40, int(limit) * 2))),
        )
        rows = [dict(r) for r in await cur.fetchall()]
        if media_kind != "all":
            rows = [r for r in rows if media_kind.lower() in str(r.get("media_kind") or "").lower()]
        for r in rows:
            r["field_overlap"] = round(_text_overlap_ratio(query, str(r.get(field) or "")), 3)
        rows.sort(key=lambda x: -x["field_overlap"])
        return rows[:limit]

    # ==========================================================================
    # 3. 1-Call Contact-Sheet Pixel Judge (EXACT_MATCH vs WRONG_CHARACTER vs CAPTION_ONLY_TRAP)
    # ==========================================================================

    async def judge_candidates_pixels(
        self,
        *,
        candidates: Sequence[dict[str, Any]],  # each has: bytes, label, caption_text?, ocr_text?
        target_character: str = "",
        must_have: str = "",
        not_to_confuse_with: str = "",
        required_on_image_text: str = "",
        namespace: str = "",
        model: Optional[str] = None,
    ) -> dict[str, Any]:
        """Stitch up to 6 candidates into a numbered contact sheet and verify REAL PIXELS in 1 Vision call."""
        cands = list(candidates)[:6]
        if not cands:
            return {"ok": True, "verdicts": [], "exact_matches": [], "rejected": []}

        sheet_bytes, valid_nums = build_contact_sheet_bytes([c.get("bytes") or b"" for c in cands])
        if not sheet_bytes:
            return {"ok": False, "error": "No valid image bytes to verify", "verdicts": [], "exact_matches": [], "rejected": []}

        rubric_lines = [
            "Ты — СТРОГИЙ визуальный судья-верификатор. Перед тобой контакт-лист с пронумерованными картинками [1]..[N].",
            "Проверяй КАЖДЫЙ тайл строго ПО РЕАЛЬНЫМ ПИКСЕЛЯМ картинки (НИКОГДА не додумывай то, чего нет на изображении!).",
        ]
        if target_character:
            rubric_lines.append(f"ЦЕЛЕВОЙ ПЕРСОНАЖ / ОБЪЕКТ: {target_character} (namespace={namespace or 'any'}).")
        if must_have:
            rubric_lines.append(f"ОБЯЗАТЕЛЬНЫЕ ВИЗУАЛЬНЫЕ ПРИЗНАКИ (must_have): {must_have}")
        if not_to_confuse_with:
            rubric_lines.append(f"НЕ ПУТАТЬ С (anti-confusion): {not_to_confuse_with}")
        if required_on_image_text:
            rubric_lines.append(
                f"ОБЯЗАТЕЛЬНЫЙ ТЕКСТ, НАПИСАННЫЙ ПРЯМО НА САМОЙ КАРТИНКЕ (на пикселях, НЕ в подписи Telegram!): «{required_on_image_text}»."
            )
            rubric_lines.append(
                "Если текста на самих пикселях тайла НЕТ (даже если в метаданных/подписи поста он был) — ставь CAPTION_ONLY_TRAP!"
            )
        rubric_lines.append(
            'Верни СТРОГО валидный JSON-массив: [{"tile": 1, "verdict": "EXACT_MATCH"|"WRONG_CHARACTER"|"FANART_OR_GENDERBEND"|"CAPTION_ONLY_TRAP"|"NOT_FOUND", '
            '"visible_text": "дословный текст на пикселях если есть", "reason": "коротко почему"}].'
        )
        prompt = "\n".join(rubric_lines)

        verdicts: list[dict[str, Any]] = []
        if self.llm is not None and hasattr(self.llm, "vision_describe"):
            raw_ans = await self.llm.vision_describe(
                sheet_bytes,
                mime_type="image/jpeg",
                prompt=prompt,
                model=model,
            )
            m = re.search(r"\[[\s\S]*\]", str(raw_ans or ""))
            if m:
                try:
                    parsed = json.loads(m.group(0))
                    if isinstance(parsed, list):
                        verdicts = [v for v in parsed if isinstance(v, dict)]
                except Exception:
                    verdicts = []
        else:
            # Offline/unit-test deterministic OCR fallback when no LLM attached
            for num in valid_nums:
                c = cands[num - 1]
                ocr = str(c.get("ocr_text") or "")
                cap = str(c.get("caption_text") or "")
                if required_on_image_text:
                    if _text_overlap_ratio(required_on_image_text, ocr) >= 0.65:
                        verdicts.append({"tile": num, "verdict": "EXACT_MATCH", "visible_text": ocr, "reason": "ocr_pixel_match"})
                    elif _text_overlap_ratio(required_on_image_text, cap) >= 0.5:
                        verdicts.append({"tile": num, "verdict": "CAPTION_ONLY_TRAP", "visible_text": ocr, "reason": "text_only_in_caption"})
                    else:
                        verdicts.append({"tile": num, "verdict": "NOT_FOUND", "visible_text": ocr, "reason": "no_text_match"})
                else:
                    verdicts.append({"tile": num, "verdict": "NOT_FOUND", "visible_text": ocr, "reason": "no_vision_llm"})

        by_tile = {int(v.get("tile") or 0): v for v in verdicts}
        exact_matches: list[dict[str, Any]] = []
        rejected: list[dict[str, Any]] = []
        for num in valid_nums:
            cand = dict(cands[num - 1])
            cand.pop("bytes", None)
            v = by_tile.get(num, {"tile": num, "verdict": "NOT_FOUND", "reason": "unscored"})
            entry = {**cand, "tile": num, "verdict": str(v.get("verdict") or "NOT_FOUND"), "visible_text": str(v.get("visible_text") or ""), "reason": str(v.get("reason") or "")}
            if entry["verdict"] == "EXACT_MATCH":
                exact_matches.append(entry)
            else:
                rejected.append(entry)
        return {
            "ok": True,
            "checked_count": len(valid_nums),
            "exact_matches": exact_matches,
            "rejected": rejected,
            "verdicts": verdicts,
        }

    # ==========================================================================
    # 4. Strict vs Creative Verified Reference Lookup
    # ==========================================================================

    async def verify_and_select_refs(
        self,
        *,
        chat_id: int,
        query: str,
        candidates: Sequence[dict[str, Any]],
        precision: str = "strict",  # strict | creative
        required_on_image_text: str = "",
        prefer_canon: bool = False,
        model: Optional[str] = None,
    ) -> dict[str, Any]:
        """Apply Visual Entity Registry + Contact-Sheet Pixel Judge + Honest Refusal Contract."""
        ent = await self.resolve_visual_entity(chat_id, query, prefer_canon=prefer_canon)
        judged = await self.judge_candidates_pixels(
            candidates=candidates,
            target_character=(ent["name"] if ent else query),
            must_have=(ent["must_have"] if ent else ""),
            not_to_confuse_with=(ent["not_to_confuse_with"] if ent else ""),
            required_on_image_text=required_on_image_text,
            namespace=(ent["namespace"] if ent else ("public_canon" if prefer_canon else "")),
            model=model,
        )
        exact = judged.get("exact_matches") or []
        rej = judged.get("rejected") or []
        if precision == "strict" and not exact:
            traps = [r for r in rej if r.get("verdict") == "CAPTION_ONLY_TRAP"]
            wrong_chars = [r for r in rej if r.get("verdict") in ("WRONG_CHARACTER", "FANART_OR_GENDERBEND")]
            return {
                "ok": True,
                "precision": "strict",
                "honest_status": "not_found_exact",
                "entity": ent,
                "exact_matches": [],
                "rejected": rej,
                "caption_traps_caught": len(traps),
                "wrong_characters_caught": len(wrong_chars),
                "message": (
                    "Точного совпадения по реальным пикселям не найдено — тихой подставы не делаю. "
                    + (f"Отсеяно ловушек с текстом только в подписи: {len(traps)}. " if traps else "")
                    + (f"Отсеяно других персонажей/неканона: {len(wrong_chars)}." if wrong_chars else "")
                ).strip(),
            }
        return {
            "ok": True,
            "precision": precision,
            "honest_status": "verified_exact" if exact else "creative_open",
            "entity": ent,
            "exact_matches": exact,
            "rejected": rej,
        }
