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
import hashlib
import io
import json
import logging
import os
import re
import shutil
import time
from pathlib import Path
from typing import Any, Optional, Sequence

from PIL import Image, ImageDraw, ImageFont, ImageOps

from .memory import ru_to_lat
from .memory_engine.associations import _stem
from .memory_engine.engine import _fts_content_terms, _scope_token
from .telemetry import emit_event

log = logging.getLogger("slavik.ref_engine")


def _norm_txt(s: str) -> str:
    return re.sub(r"[\W_]+", " ", (s or "").lower().replace("ё", "е")).strip()


def _parse_tile_num(val: Any) -> int:
    """Safely extract positive integer tile number from Vision JSON (handles 2, '2', '[2]', 'tile 2')."""
    if isinstance(val, int) and not isinstance(val, bool):
        return val if val > 0 else 0
    m = re.search(r"\d+", str(val or ""))
    return int(m.group(0)) if m else 0


def _atomic_write_in_dir(dir_fd: int, rel_name: str, payload: bytes) -> bool:
    """Crash-safe, symlink-safe atomic write inside an open directory fd (no short writes, no TOCTOU)."""
    tmp_name = f".tmp_{os.getpid()}_{time.time_ns()}_{hashlib.sha1(rel_name.encode('utf-8')).hexdigest()[:8]}"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(tmp_name, flags, 0o644, dir_fd=dir_fd)
    try:
        view = memoryview(payload)
        written = 0
        while written < len(view):
            n = os.write(fd, view[written:])
            if n <= 0:
                raise OSError("short write")
            written += n
        os.close(fd)
        fd = -1
        os.replace(tmp_name, rel_name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        return True
    except Exception:
        if fd >= 0:
            try:
                os.close(fd)
            except Exception:
                pass
        try:
            os.unlink(tmp_name, dir_fd=dir_fd)
        except Exception:
            pass
        return False


def _prune_sticker_cache(cache_root: Path, *, max_packs: int = 40) -> None:
    """Keep persistent sticker pack cache bounded by LRU mtime."""
    try:
        dirs = [d for d in cache_root.iterdir() if d.is_dir() and not d.is_symlink()]
        if len(dirs) <= max_packs:
            return
        dirs.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        for old_d in dirs[max_packs:]:
            shutil.rmtree(old_d, ignore_errors=True)
    except Exception:
        pass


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


def _load_badge_font(size: int = 18) -> Any:
    for fp_f in (
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "/usr/share/fonts/dejavu-sans-fonts/DejaVuSans-Bold.ttf",
    ):
        if Path(fp_f).is_file():
            try:
                return ImageFont.truetype(fp_f, size)
            except Exception:
                pass
    return None


def build_contact_sheet_bytes(
    images: Sequence[bytes],
    *,
    cols: int = 4,
    thumb_size: int = 300,
    max_tiles: int = 20,
    start_index: int = 1,
    quality: int = 90,
) -> tuple[bytes, list[int]]:
    """Stitch up to `max_tiles` (default 20, max 24) image/sticker byte blobs into a crisp numbered
    contact sheet on a light-neutral RGBA backdrop so both dark outlines & white speech bubbles are sharp."""
    loaded: list[tuple[int, Image.Image]] = []
    valid_indices: list[int] = []
    cap = max(1, min(24, int(max_tiles)))
    base = max(1, int(start_index))
    for offset, raw in enumerate(list(images)[:cap]):
        num = base + offset
        if not raw:
            continue
        try:
            with Image.open(io.BytesIO(raw)) as im:
                if im.mode in ("RGBA", "LA") or ("transparency" in getattr(im, "info", {})):
                    rgba = im.convert("RGBA")
                    bg = Image.new("RGBA", rgba.size, (236, 239, 245, 255))
                    rgb = Image.alpha_composite(bg, rgba).convert("RGB")
                else:
                    rgb = im.convert("RGB")
                rgb = ImageOps.contain(rgb, (int(thumb_size), int(thumb_size)))
                loaded.append((num, rgb))
                valid_indices.append(num)
        except Exception:
            continue
    if not loaded:
        return b"", []
    c = max(1, min(int(cols), len(loaded)))
    r = (len(loaded) + c - 1) // c
    cell = int(thumb_size) + 28
    sheet = Image.new("RGB", (c * cell, r * cell), (34, 38, 46))
    draw = ImageDraw.Draw(sheet)
    bfont = _load_badge_font(18 if thumb_size >= 240 else 14)
    for pos, (num, im) in enumerate(loaded):
        cx0 = (pos % c) * cell + 4
        cy0 = (pos // c) * cell + 4
        cx1 = cx0 + cell - 8
        cy1 = cy0 + cell - 8
        draw.rectangle([(cx0, cy0), (cx1, cy1)], fill=(236, 239, 245), outline=(95, 105, 125), width=2)
        gx = (pos % c) * cell + (cell - im.width) // 2
        gy = (pos // c) * cell + (cell - im.height) // 2
        sheet.paste(im, (gx, gy))
        bx, by = cx0 + 4, cy0 + 4
        lbl = f"[{num}]"
        bw = max(46, 13 * len(lbl) + 12)
        draw.rectangle([(bx, by), (bx + bw, by + 26)], fill=(255, 215, 0), outline=(20, 20, 20), width=1)
        draw.text((bx + 6, by + 3), lbl, fill=(0, 0, 0), font=bfont)
    buf = io.BytesIO()
    sheet.save(buf, format="JPEG", quality=quality)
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


def _extract_json_array(raw_text: Any) -> list[dict[str, Any]]:
    """Robustly extract the last valid JSON list of dicts from Vision output (immune to '[1]..[N]' tile prose!)."""
    s = str(raw_text or "").strip()
    if not s:
        return []
    # Strip markdown code fences if present
    s = re.sub(r"```(?:json)?\s*([\s\S]*?)```", r"\1", s, flags=re.I)
    dec = json.JSONDecoder()
    best: list[dict[str, Any]] = []
    idx = 0
    while True:
        pos = s.find("[", idx)
        if pos < 0:
            break
        try:
            obj, end = dec.raw_decode(s, pos)
            if isinstance(obj, list):
                dicts = [x for x in obj if isinstance(x, dict)]
                if dicts or not best:
                    best = dicts
            idx = end
        except Exception:
            idx = pos + 1
    return best


def _entity_name_matches_query(name: str, q_words: list[str], qnorm: str) -> bool:
    nn = _norm_txt(name)
    if not nn:
        return False
    # Exact token / phrase match with word boundaries (never substring-collide "кот" in "который"!)
    if re.search(rf"(?<!\w){re.escape(nn)}(?!\w)", qnorm):
        return True
    parts = nn.split()
    if len(parts) == 1:
        p0 = parts[0]
        if len(p0) <= 2:
            return any(qw == p0 for qw in q_words)
        if len(p0) == 3:
            # Exact Russian case declensions for 3-letter names (e.g. Зая -> Заю/Зае/Заей, Кот -> Кота/Котом)
            # without matching unrelated prefix words like "запрос"/"завтра"/"который"!
            if p0[-1] in "аяуюыиеоьй":
                root = p0[:-1]
                forms = {p0} | {root + sfx for sfx in ("а", "я", "у", "ю", "е", "и", "о", "ы", "ей", "ой", "ёй")}
            else:
                forms = {p0} | {p0 + sfx for sfx in ("а", "я", "у", "ю", "е", "и", "ы", "ом", "ем", "ов", "ев")}
            return any(qw in forms for qw in q_words)
        st = _ru_stem(p0)
        if len(st) >= 3:
            return any(qw.startswith(st) and abs(len(qw) - len(p0)) <= 3 for qw in q_words)
    return False


_TRAIT_STOP = {_stem(w) for w in (
    "шарик персонаж картинка фото стикер реф референс найди покажи цвет образ внешность "
    "нарисуй герой портрет изображение для как это или где что тот эта под над без при "
    "персонажи найдите показать найти покажите рефы такой которая его она они мне очень "
    "the and with image photo sticker character"
).split()}


def _trait_stems(text: str) -> set[str]:
    return {_stem(w) for w in _norm_txt(text).split() if len(w) >= 3 and w.isalpha()} - _TRAIT_STOP


def _entity_traits(ent: dict[str, Any]) -> set[str]:
    return _trait_stems(f"{ent.get('must_have') or ''} {ent.get('aliases') or ''}")


def _entity_names(ent: dict[str, Any]) -> list[str]:
    return [ent["name"], ent["slug"]] + [a.strip() for a in (ent.get("aliases") or "").split(",") if a.strip()]


def _decode_anchors(raw: str) -> list[int]:
    try:
        ids = json.loads(raw or "[]")
        return [int(v) for v in ids if str(v).isdigit() and int(v) > 0] if isinstance(ids, list) else []
    except (ValueError, TypeError):
        return []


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
        seen_keys: set[tuple[str, str]] = set()
        seen_names: set[tuple[str, str]] = set()
        for r in await cur.fetchall():
            d = dict(r)
            sl = str(d.get("slug") or "")
            ns = str(d.get("namespace") or "community_oc")
            key = (ns, sl)
            # Local chat visual entity card takes precedence within the same namespace,
            # while keeping global public_canon available for explicit prefer_canon=True queries!
            if key in seen_keys and int(d.get("chat_id") or 0) != cid:
                continue
            # Distinct people can share a display name. Preserve the resolver's ambiguity guard.
            name_key = (ns, _norm_txt(d["name"]))
            if ns != "real_person" and name_key in seen_names:
                continue
            seen_keys.add(key)
            seen_names.add(name_key)
            d["is_federated"] = int(d.get("chat_id") or 0) not in (0, cid)
            d["anchor_media_ids"] = _decode_anchors(d.get("anchor_media_ids"))
            out.append(d)
        from .visual_identity import cards
        for learned in await cards(self.db, cid):
            name_key = (learned["namespace"], _norm_txt(learned["name"]))
            if learned["namespace"] != "real_person" and name_key in seen_names:
                continue
            seen_names.add(name_key)
            out.append(learned)
        return out

    async def delete_visual_entity(self, chat_id: int, slug: str) -> None:
        await self._ensure_schema()
        async with self.db._write_lock:
            await self.db.conn.execute(
                "DELETE FROM visual_sightings WHERE chat_id = ? AND slug = ?", (int(chat_id), str(slug))
            )
            await self.db.conn.execute(
                "DELETE FROM visual_entities WHERE chat_id = ? AND slug = ?",
                (int(chat_id), str(slug)),
            )
            await self.db.conn.commit()

    async def resolve_visual_entities(
        self,
        chat_id: int,
        query: str,
        *,
        prefer_canon: bool = False,
        max_entities: int = 8,
        appearance: str = "",
        include_trait_matches: bool = True,
        preloaded_entities: Optional[list[dict[str, Any]]] = None,
    ) -> list[dict[str, Any]]:
        """Match ALL distinct registered/learned Visual Entities named in `query` (case-inflection aware),
        so multi-character queries like 'Гемини Гемма Клод Мистраль' never silently drop 3 of 4 characters."""
        entities = preloaded_entities if preloaded_entities is not None else await self.list_visual_entities(chat_id)
        qnorm = _norm_txt(query)
        appearance = appearance.strip()
        if not qnorm and not appearance:
            return []
        q_words = qnorm.split()
        matches: list[tuple[int, int, dict[str, Any]]] = []
        unmatched = []
        for ent in entities:
            names = _entity_names(ent)
            matched = any(_entity_name_matches_query(n, q_words, qnorm) for n in names)
            if not matched:
                unmatched.append(ent)
                continue
            prio = 3 if _norm_txt(ent["name"]) == qnorm else 0
            if prefer_canon and ent["namespace"] == "public_canon":
                prio += 10
            elif not prefer_canon and ent["namespace"] == "community_oc" and int(ent["chat_id"]) == int(chat_id):
                prio += 10
            # Track earliest mention position in query for deterministic natural ordering
            pos = len(qnorm)
            for n in names:
                nn = _norm_txt(n)
                if nn:
                    idx = qnorm.find(nn[:4] if len(nn) >= 4 else nn)
                    if idx >= 0 and idx < pos:
                        pos = idx
            matches.append((prio, -pos, ent))
        matches.sort(key=lambda x: (-x[0], -x[1]))
        ordered = [ent for _, _, ent in matches]
        if include_trait_matches and (appearance or not ordered):
            target = _trait_stems(appearance or query)
            traits = []
            for ent in unmatched:
                features = _entity_traits(ent)
                count = len(target & features)
                if count:
                    traits.append((count, count / len(target | features), ent))
            traits.sort(key=lambda x: (-x[0], -x[1]))
            ordered.extend(ent for _, _, ent in traits)
        if not ordered:
            emit_event(
                "ref_entity_resolve",
                chat_id=int(chat_id),
                ok=True,
                echo_info=False,
                data={"query": query[:160], "prefer_canon": prefer_canon, "matched": False},
            )
            return []
        # Guard ambiguous same-display-name real_person collisions
        real_by_name: dict[str, set[str]] = {}
        for d in ordered:
            if d.get("namespace") == "real_person":
                real_by_name.setdefault(_norm_txt(str(d.get("name") or "")), set()).add(str(d.get("slug") or ""))
        chosen: list[dict[str, Any]] = []
        seen_names: set[str] = set()
        seen_slugs: set[str] = set()
        for d in ordered:
            sl = str(d.get("slug") or "")
            nm = _norm_txt(str(d.get("name") or ""))
            if d.get("namespace") == "real_person" and len(real_by_name.get(nm, ())) > 1:
                continue
            if sl in seen_slugs or (nm and nm in seen_names):
                continue
            seen_slugs.add(sl)
            if nm:
                seen_names.add(nm)
            chosen.append(d)
            if len(chosen) >= max(1, int(max_entities)):
                break
        if chosen:
            emit_event(
                "ref_entity_resolve",
                chat_id=int(chat_id),
                ok=True,
                echo_info=False,
                data={
                    "query": query[:160],
                    "prefer_canon": prefer_canon,
                    "matched": True,
                    "count": len(chosen),
                    "names": [c.get("name", "") for c in chosen[:8]],
                    "name": chosen[0].get("name", ""),
                    "slug": chosen[0].get("slug", ""),
                    "namespace": chosen[0].get("namespace", ""),
                    "anchor_media_ids": (chosen[0].get("anchor_media_ids") or [])[:8],
                },
            )
        return chosen

    async def resolve_visual_entity(
        self, chat_id: int, query: str, *, prefer_canon: bool = False
    ) -> Optional[dict[str, Any]]:
        """Match a query against registered Visual Entities (returns top single entity)."""
        ents = await self.resolve_visual_entities(chat_id, query, prefer_canon=prefer_canon, max_entities=1)
        return ents[0] if ents else None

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
        allow_nsfw: bool = False,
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
            # Multimodal VLM OCR fallback (Meta Muse Ember in SFW; skip in background NSFW indexing to save non-moderated Vision quota)
            llm_ref = getattr(self, "llm", None)
            if (
                raw
                and (not allow_nsfw)
                and len(re.findall(r"[A-Za-zА-Яа-яЁё0-9]", ocr_text or "")) < 4
                and llm_ref is not None
                and hasattr(llm_ref, "ocr_image")
                and getattr(getattr(llm_ref, "settings", None), "openrouter_api_key", "")
            ):
                mk_l = str(media_kind or "").strip().lower()
                vd_l = str(visual_desc or "").lower()
                has_text_cue = (
                    mk_l in ("стикер", "sticker")
                    or bool(re.search(r"надпис|текст|подпис|мем|афиш|таблич|скрин|обложк|цитат|букв|слово|«|\"", vd_l))
                )
                if has_text_cue:
                    try:
                        vlm_ocr = await asyncio.wait_for(
                            llm_ref.ocr_image(raw, allow_nsfw=False),
                            timeout=16.0,
                        )
                        if vlm_ocr and len(re.findall(r"[A-Za-zА-Яа-яЁё0-9]", vlm_ocr)) >= 2:
                            ocr_text = vlm_ocr
                    except Exception:
                        pass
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
                (
                    _scope_token(cid),
                    caption_text[:800].replace("ё", "е").replace("Ё", "Е"),
                    (ocr_text or "")[:1200].replace("ё", "е").replace("Ё", "Е"),
                    visual_desc[:800].replace("ё", "е").replace("Ё", "Е"),
                    sk,
                    sr,
                ),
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
        """Stitch up to 8 candidates into a high-res numbered contact sheet and verify REAL PIXELS in 1 Vision call."""
        cands = list(candidates)[:8]
        if not cands:
            return {"ok": True, "verdicts": [], "exact_matches": [], "rejected": [], "sheet_bytes": b""}

        sheet_bytes, valid_nums = await asyncio.to_thread(
            build_contact_sheet_bytes,
            [c.get("bytes") or b"" for c in cands],
            cols=(4 if len(cands) > 6 else 3),
            thumb_size=380,
            max_tiles=8,
            quality=92,
        )
        if not sheet_bytes:
            return {"ok": False, "error": "No valid image bytes to verify", "verdicts": [], "exact_matches": [], "rejected": [], "sheet_bytes": b""}

        if namespace == "canon_vs_fanart" and not required_on_image_text:
            rubric_lines = [
                "Ты — объективный визуальный эксперт-инспектор референсов. Перед тобой контакт-лист с пронумерованными картинками [1]..[N].",
                "Оценивай КАЖДЫЙ тайл строго ПО РЕАЛЬНЫМ ПИКСЕЛЯМ картинки (одежда, волосы, форма тела, цвета, стиль, фон) — НИКОГДА не верь подписям вслепую и не выдумывай неизвестный тебе канон!",
                "- Если в кадре несколько героев с именными плашками, назови позицию цели и отличия от соседей. Имя в подписи чужого арта не доказывает личность персонажа.",
                "- Ставь EXACT_MATCH если это чистый самостоятельный образ/портрет/стикер/спрайт целевого персонажа, совпадающий с указанными визуальными признаками (если они заданы).",
                "- Ставь FANART_OR_GENDERBEND если это очевидный фанарт, пародия, AU-переодевание, мем-переделка/костюм другого фандома, кроссовер или шумная сюжетная сцена/комикс, искажающая базовый облик персонажа.",
                "- Ставь WRONG_CHARACTER если на картинке вообще другой персонаж, скриншот текста/кода, случайный смайл или предмет не по теме.",
                "В поле style_note кратко и конкретно опиши ФАКТИЧЕСКУЮ ВНЕШНОСТЬ на пикселях (что реально нарисовано: одежда, цвета, вид, формат, почему это чистый образ или фанарт/мем).",
            ]
        else:
            rubric_lines = [
                "Ты — СТРОГИЙ визуальный судья-верификатор. Перед тобой контакт-лист с пронумерованными картинками [1]..[N].",
                "Проверяй КАЖДЫЙ тайл строго ПО РЕАЛЬНЫМ ПИКСЕЛЯМ картинки (НИКОГДА не додумывай то, чего нет на изображении!).",
                "ВАЖНО: если СРАЗУ НЕСКОЛЬКО тайлов подходят (например, 2 разных стикера/версии с тем же текстом) — поставь EXACT_MATCH ВСЕМ подходящим, а в поле style_note кратко опиши разницу (стиль, оригинал/маскот/рисованная версия/хуманизация, поза, детали)!",
                "КРИТИЧЕСКОЕ ПРАВИЛО РАЗНЫХ СТИЛЕЙ: один и тот же персонаж часто существует в НЕСКОЛЬКИХ стилях одновременно (оригинальный спрайт/маскот/кадр И хуманизация/чиби-арт). НИКОГДА не бракуй тайл как WRONG_CHARACTER только из-за другого стиля рисовки, если на пикселях есть целевой текст и персонаж/признаки подходят! Ставь WRONG_CHARACTER только если на картинке явно ДРУГОЙ посторонний персонаж.",
            ]
        if namespace == "canon_vs_fanart":
            rubric_lines.append("В JSON каждого тайла добавь character_label (дословная именная плашка нарисованного персонажа именно под его лицом, иначе пусто) и location (место героя). Не бери названия предметов, логотипы, подписи поста, лица реальных людей или чужое имя в реплике.")
        if target_character:
            ns_sfx = f" (namespace={namespace})" if namespace and namespace != "canon_vs_fanart" else ""
            rubric_lines.append(f"ЦЕЛЕВОЙ ПЕРСОНАЖ / ОБЪЕКТ: {target_character}{ns_sfx}.")
        if must_have:
            rubric_lines.append(f"ОБЯЗАТЕЛЬНЫЕ ВИЗУАЛЬНЫЕ ПРИЗНАКИ (must_have): {must_have}")
        if not_to_confuse_with:
            rubric_lines.append(f"НЕ ПУТАТЬ С (anti-confusion): {not_to_confuse_with}")
        if required_on_image_text:
            rubric_lines.append(
                f"ОБЯЗАТЕЛЬНЫЙ ТЕКСТ, НАПИСАННЫЙ ПРЯМО НА САМОЙ КАРТИНКЕ (на пикселях, НЕ в подписи Telegram!): «{required_on_image_text}»."
            )
            rubric_lines.append(
                "Допускаются мелкие отличия пунктуации или пропуск вводного приветствия, если ключевая фраза ДОСЛОВНО присутствует на пикселях."
            )
            rubric_lines.append(
                "Если текста на самих пикселях тайла НЕТ (даже если он был в подписи поста) — ставь CAPTION_ONLY_TRAP! Если на картинке ДРУГАЯ фраза — ставь WRONG_TEXT!"
            )
        rubric_lines.append(
            'Верни СТРОГО валидный JSON-массив: [{"tile": 1, "verdict": "EXACT_MATCH"|"WRONG_TEXT"|"WRONG_CHARACTER"|"FANART_OR_GENDERBEND"|"CAPTION_ONLY_TRAP"|"NOT_FOUND", '
            '"visible_text": "дословный текст на пикселях если есть", "style_note": "стиль/поза/детали/чем отличается от других вариантов", "reason": "коротко почему"}].'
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
            verdicts = _extract_json_array(raw_ans)
        else:
            # Offline/unit-test deterministic OCR fallback when no LLM attached
            for num in valid_nums:
                c = cands[num - 1]
                ocr = str(c.get("ocr_text") or "")
                cap = str(c.get("caption_text") or "")
                if required_on_image_text:
                    if _text_overlap_ratio(required_on_image_text, ocr) >= 0.65:
                        verdicts.append({"tile": num, "verdict": "EXACT_MATCH", "visible_text": ocr, "style_note": "", "reason": "ocr_pixel_match"})
                    elif _text_overlap_ratio(required_on_image_text, cap) >= 0.5:
                        verdicts.append({"tile": num, "verdict": "CAPTION_ONLY_TRAP", "visible_text": ocr, "style_note": "", "reason": "text_only_in_caption"})
                    else:
                        verdicts.append({"tile": num, "verdict": "NOT_FOUND", "visible_text": ocr, "style_note": "", "reason": "no_text_match"})
                else:
                    verdicts.append({"tile": num, "verdict": "NOT_FOUND", "visible_text": ocr, "style_note": "", "reason": "no_vision_llm"})

        by_tile = {_parse_tile_num(v.get("tile")): v for v in verdicts if _parse_tile_num(v.get("tile")) > 0}
        exact_matches: list[dict[str, Any]] = []
        rejected: list[dict[str, Any]] = []
        for num in valid_nums:
            cand = dict(cands[num - 1])
            cand.pop("bytes", None)
            v = by_tile.get(num, {"tile": num, "verdict": "NOT_FOUND", "reason": "unscored"})
            entry = {
                **cand,
                "tile": num,
                "verdict": str(v.get("verdict") or "NOT_FOUND"),
                "visible_text": str(v.get("visible_text") or ""),
                "character_label": str(v.get("character_label") or ""),
                "location": str(v.get("location") or ""),
                "style_note": str(v.get("style_note") or ""),
                "reason": str(v.get("reason") or ""),
            }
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
            "sheet_bytes": sheet_bytes,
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

    # ==========================================================================
    # 5. Deep Multi-Pack Sticker Discovery, Persistent Cache & Parallel Vision Sweep
    # ==========================================================================

    @staticmethod
    def _query_match_tokens(query: str, on_image_text: str = "") -> list[str]:
        """Extract clean Russian + Latin translit keywords for pack/message relevance scoring."""
        stop = {
            "привет", "можно", "просто", "это", "как", "что", "где", "найди", "найти", "поищи",
            "стикер", "стикеры", "стикерпак", "картинка", "картинку", "реф", "референс", "фото",
            "текст", "тексту", "надпись", "надписи", "арт", "чата", "чате", "по", "на", "из", "но",
        }
        raw = f"{query or ''} {on_image_text or ''}"
        toks: list[str] = []
        for w in re.findall(r"[a-zA-Zа-яА-ЯёЁ0-9]{2,}", raw.lower().replace("ё", "е")):
            if w in stop:
                continue
            if w not in toks:
                toks.append(w)
            st = _ru_stem(w)
            if len(st) >= 3 and st not in toks:
                toks.append(st)
            lat = ru_to_lat(w)
            if lat and len(lat) >= 3 and lat not in toks:
                toks.append(lat)
            lat_st = ru_to_lat(st) if len(st) >= 3 else ""
            if lat_st and len(lat_st) >= 3 and lat_st not in toks:
                toks.append(lat_st)
        return toks[:16]

    async def discover_chat_sticker_packs(
        self,
        client: Any,
        chat_id: int,
        *,
        query: str = "",
        on_image_text: str = "",
        max_packs: int = 30,
        scan_recent: int = 600,
    ) -> list[dict[str, Any]]:
        """Discover ALL relevant sticker packs in a chat across 5 sources:
          1) Supergroup linked official pack
          2) Full-history `t.me/addstickers/<short_name>` link search
          3) Query-anchored Telegram history search + ±5 neighborhood stickers
          4) Recent sticker messages in chat
          5) Local `stickers` table
        Ranks packs by query/translit relevance first so ALL character packs (new + original) surface!
        """
        packs: dict[str, dict[str, Any]] = {}
        seen_sid_to_sname: dict[int, str] = {}
        cid = int(chat_id)
        q_tokens = self._query_match_tokens(query, on_image_text)

        def _register(sname: str, *, title: str = "", pack_count: int = 0, sample_msg_id: int = 0,
                      is_group: bool = False, query_near: bool = False, add_count: int = 0, source: str = "") -> None:
            sn = re.sub(r"[^a-zA-Z0-9_]", "", (sname or "").strip())
            if not sn:
                return
            ent = packs.setdefault(sn, {
                "short_name": sn,
                "title": title or sn,
                "pack_count": int(pack_count or 0),
                "count_in_chat": 0,
                "is_group_pack": False,
                "query_near": False,
                "sample_msg_id": int(sample_msg_id or 0),
                "sources": [],
            })
            if title and (ent["title"] == sn or len(title) > len(ent["title"])):
                ent["title"] = title
            if pack_count and int(pack_count) > int(ent["pack_count"]):
                ent["pack_count"] = int(pack_count)
            ent["count_in_chat"] += int(add_count)
            if is_group:
                ent["is_group_pack"] = True
            if query_near:
                ent["query_near"] = True
            if sample_msg_id and not ent["sample_msg_id"]:
                ent["sample_msg_id"] = int(sample_msg_id)
            if source and source not in ent["sources"]:
                ent["sources"].append(source)

        if client is not None:
            from telethon.tl.types import DocumentAttributeSticker, InputStickerSetID, InputStickerSetShortName
            from telethon.tl.functions.messages import GetStickerSetRequest
            from telethon.tl.functions.channels import GetFullChannelRequest

            sem_meta = asyncio.Semaphore(6)

            async def _resolve_by_id(sid: int, shash: int, sample_mid: int, *, query_near: bool = False, src: str = "recent") -> None:
                if sid in seen_sid_to_sname:
                    sn_c = seen_sid_to_sname[sid]
                    if not sn_c.startswith("id_"):
                        _register(sn_c, sample_msg_id=sample_mid, query_near=query_near, add_count=1, source=src)
                    return
                if not sid or not shash:
                    return
                try:
                    async with sem_meta:
                        res_ss = await client(GetStickerSetRequest(stickerset=InputStickerSetID(id=sid, access_hash=shash), hash=0))
                    sn_real = str(getattr(res_ss.set, "short_name", "") or "")
                    st_title = str(getattr(res_ss.set, "title", "") or sn_real)
                    st_cnt = int(getattr(res_ss.set, "count", 0) or 0)
                    if sn_real:
                        seen_sid_to_sname[sid] = sn_real
                        _register(sn_real, title=st_title, pack_count=st_cnt, sample_msg_id=sample_mid,
                                  query_near=query_near, add_count=1, source=src)
                    else:
                        seen_sid_to_sname[sid] = f"id_{sid}"
                except Exception:
                    seen_sid_to_sname[sid] = f"id_{sid}"

            async def _resolve_by_short_name(sn_raw: str, sample_mid: int, *, query_near: bool = False, src: str = "link") -> None:
                sn = re.sub(r"[^a-zA-Z0-9_]", "", (sn_raw or "").strip())
                if not sn:
                    return
                if sn in packs and packs[sn].get("pack_count", 0) > 0:
                    _register(sn, sample_msg_id=sample_mid, query_near=query_near, add_count=1, source=src)
                    return
                try:
                    async with sem_meta:
                        res_ss = await client(GetStickerSetRequest(stickerset=InputStickerSetShortName(short_name=sn), hash=0))
                    st_title = str(getattr(res_ss.set, "title", "") or sn)
                    st_cnt = int(getattr(res_ss.set, "count", 0) or 0)
                    _register(sn, title=st_title, pack_count=st_cnt, sample_msg_id=sample_mid,
                              query_near=query_near, add_count=1, source=src)
                except Exception:
                    pass

            async def _extract_from_msg(m: Any, *, query_near: bool = False, src: str = "recent") -> None:
                if not m:
                    return
                txt = str(getattr(m, "raw_text", "") or getattr(m, "message", "") or "")
                for lm in re.finditer(r"addstickers/([a-zA-Z0-9_]{3,64})", txt, re.I):
                    await _resolve_by_short_name(lm.group(1), int(m.id), query_near=query_near, src="addstickers_link")
                doc = getattr(getattr(m, "media", None), "document", None)
                if not doc:
                    return
                st_attr = next((a for a in (doc.attributes or []) if isinstance(a, DocumentAttributeSticker)), None)
                if not st_attr:
                    return
                ss = getattr(st_attr, "stickerset", None)
                sid = int(getattr(ss, "id", 0) or 0)
                shash = int(getattr(ss, "access_hash", 0) or 0)
                sname = str(getattr(ss, "short_name", "") or "")
                if sname:
                    await _resolve_by_short_name(sname, int(m.id), query_near=query_near, src=src)
                elif sid and shash:
                    await _resolve_by_id(sid, shash, int(m.id), query_near=query_near, src=src)

            # 1. Supergroup official linked pack
            try:
                full = await client(GetFullChannelRequest(channel=cid))
                g_ss = getattr(getattr(full, "full_chat", None), "stickerset", None)
                if g_ss and getattr(g_ss, "short_name", None):
                    _register(
                        str(g_ss.short_name),
                        title=str(getattr(g_ss, "title", "") or g_ss.short_name),
                        pack_count=int(getattr(g_ss, "count", 0) or 0),
                        is_group=True, add_count=5, source="group_pack",
                    )
            except Exception:
                pass

            # 2. Full-history search for `t.me/addstickers/` links (catches older/original packs from months ago!)
            try:
                link_names: list[tuple[str, int]] = []
                async for m in client.iter_messages(cid, search="addstickers", limit=100):
                    txt = str(getattr(m, "raw_text", "") or getattr(m, "message", "") or "")
                    for lm in re.finditer(r"addstickers/([a-zA-Z0-9_]{3,64})", txt, re.I):
                        link_names.append((lm.group(1), int(m.id)))
                uniq_links: dict[str, int] = {}
                for sn_l, mid_l in link_names:
                    uniq_links.setdefault(sn_l, mid_l)
                await asyncio.gather(
                    *(_resolve_by_short_name(sn_l, mid_l, src="addstickers_link") for sn_l, mid_l in list(uniq_links.items())[:35]),
                    return_exceptions=True,
                )
            except Exception as e:
                log.debug("discover addstickers search skipped: %s", e)

            # 3. Multi-angle query-anchored Telegram history search + ±18 neighborhood stickers!
            # Prioritizes distinctive 2-word phrases from `on_image_text` (e.g. "просто зайка") BEFORE broad single words,
            # so older/original sticker packs buried 300K messages back surface immediately alongside recent packs!
            _META_STOP = {
                "стикер", "стикеры", "стикерпак", "найди", "картинка", "текст", "реф", "референс", "фото", "арт",
            }
            _GREET_STOP = {"привет", "всем", "хай", "здарова", "ку", "дратути"}
            search_seeds: list[str] = []
            seen_seeds: set[str] = set()

            def _add_seed(s_raw: str) -> None:
                s_c = re.sub(r"\s+", " ", (s_raw or "").strip())
                if len(s_c) < 3:
                    return
                kl = s_c.lower()
                if kl not in seen_seeds:
                    seen_seeds.add(kl)
                    search_seeds.append(s_c)

            if on_image_text:
                on_words = [
                    w for w in re.findall(r"[а-яА-ЯёЁa-zA-Z0-9]{2,}", on_image_text)
                    if w.lower() not in _META_STOP
                ]
                content_words = [w for w in on_words if w.lower() not in _GREET_STOP]
                # Trailing & leading distinctive bigrams (e.g. "просто зайка" catches the exact historical thread!)
                if len(content_words) >= 2:
                    _add_seed(f"{content_words[-2]} {content_words[-1]}")
                if len(content_words) >= 3:
                    _add_seed(f"{content_words[0]} {content_words[1]}")
                for w in sorted(content_words, key=lambda x: -len(x)):
                    if len(w) >= 4 and w.lower() not in ("можно", "просто", "только", "очень", "когда"):
                        _add_seed(w)
                        if len(search_seeds) >= 4:
                            break
            if query:
                q_words = [
                    w for w in re.findall(r"[а-яА-ЯёЁa-zA-Z0-9]{3,}", query)
                    if w.lower() not in _META_STOP and w.lower() not in _GREET_STOP
                ]
                for w in q_words:
                    _add_seed(w)
                    if len(search_seeds) >= 5:
                        break
                if len(search_seeds) < 5 and len(query.strip()) <= 28:
                    _add_seed(query.strip())

            anchor_mids: list[int] = []
            seen_anchors: set[int] = set()
            for sq in search_seeds[:5]:
                per_seed_mids: list[int] = []
                try:
                    async for m in client.iter_messages(cid, search=sq, limit=25):
                        await _extract_from_msg(m, query_near=True, src="query_search")
                        mid_i = int(m.id)
                        if mid_i not in seen_anchors:
                            seen_anchors.add(mid_i)
                            per_seed_mids.append(mid_i)
                except Exception:
                    continue
                # Keep up to 8 anchors per seed (newest 6 + oldest 2) so rare historical phrases never miss mid-history hits!
                if len(per_seed_mids) <= 8:
                    picked_a = per_seed_mids
                else:
                    picked_a = per_seed_mids[:6] + per_seed_mids[-2:]
                anchor_mids.extend(picked_a)

            # Inspect ±18 neighborhood around anchor hits (batched 100/call) to catch stickers posted in the same thread!
            if anchor_mids:
                neigh_ids: set[int] = set()
                for am in anchor_mids[:16]:
                    for d in range(-18, 19):
                        if am + d > 0:
                            neigh_ids.add(am + d)
                sorted_nids = sorted(neigh_ids)[:400]
                for b_start in range(0, len(sorted_nids), 100):
                    batch_ids = sorted_nids[b_start : b_start + 100]
                    try:
                        n_msgs = await client.get_messages(cid, ids=batch_ids)
                        for nm in (n_msgs or []):
                            if nm is not None:
                                await _extract_from_msg(nm, query_near=True, src="query_neighbor")
                    except Exception:
                        pass

            # 4. Recent sticker messages in chat
            try:
                pending_id_res: dict[int, tuple[int, int]] = {}
                async for m in client.iter_messages(cid, limit=max(100, min(1500, int(scan_recent)))):
                    doc = getattr(getattr(m, "media", None), "document", None)
                    if not doc:
                        continue
                    st_attr = next((a for a in (doc.attributes or []) if isinstance(a, DocumentAttributeSticker)), None)
                    if not st_attr:
                        continue
                    ss = getattr(st_attr, "stickerset", None)
                    sid = int(getattr(ss, "id", 0) or 0)
                    shash = int(getattr(ss, "access_hash", 0) or 0)
                    sname = str(getattr(ss, "short_name", "") or "")
                    if sname:
                        _register(sname, sample_msg_id=int(m.id), add_count=1, source="recent")
                    elif sid and shash:
                        if sid in seen_sid_to_sname:
                            sn_c = seen_sid_to_sname[sid]
                            if not sn_c.startswith("id_"):
                                _register(sn_c, sample_msg_id=int(m.id), add_count=1, source="recent")
                        elif sid not in pending_id_res and len(pending_id_res) < 28:
                            pending_id_res[sid] = (shash, int(m.id))
                if pending_id_res:
                    await asyncio.gather(
                        *(_resolve_by_id(sid, shash, mid, src="recent") for sid, (shash, mid) in pending_id_res.items()),
                        return_exceptions=True,
                    )
            except Exception as e:
                log.debug("discover recent stickers skipped: %s", e)

        # 5. Also include approved local stickers table packs matching query
        try:
            if self.db is not None and self.db.conn is not None:
                cur_s = await self.db.conn.execute(
                    "SELECT pack_short, pack_title, COUNT(*) AS cnt FROM stickers WHERE approved = 1 AND pack_short != '' GROUP BY pack_short"
                )
                for sr in await cur_s.fetchall():
                    _register(str(sr["pack_short"]), title=str(sr["pack_title"] or sr["pack_short"]),
                              pack_count=int(sr["cnt"] or 0), source="local_stickers")
        except Exception:
            pass

        # Score relevance: direct query/translit match in short_name/title ALWAYS dominates!
        for ent in packs.values():
            hay = _norm_txt(f"{ent['short_name']} {ent['title']} {ru_to_lat(ent['title'])}")
            rel = 0
            matched_toks: list[str] = []
            for t in q_tokens:
                if len(t) >= 3 and t in hay:
                    rel += 100
                    matched_toks.append(t)
            if ent.get("query_near"):
                rel += 45
            if ent.get("is_group_pack"):
                rel += 20
            rel += min(25, int(ent.get("count_in_chat") or 0) * 2)
            ent["relevance_score"] = rel
            ent["matched_tokens"] = matched_toks[:5]

        ranked = sorted(
            packs.values(),
            key=lambda x: (-int(x["relevance_score"]), -int(x["count_in_chat"]), x["short_name"]),
        )
        return ranked[:max_packs]

    async def download_sticker_pack_cached(
        self,
        client: Any,
        short_name: str,
        *,
        cache_root: Path,
        limit: int = 200,
    ) -> dict[str, Any]:
        """Download ALL stickers of a Telegram pack (up to `limit`, default 200) into a persistent
        symlink-safe cache directory `<cache_root>/<safe_short_name>/` with deterministic `manifest.json`."""
        sname = re.sub(r"[^a-zA-Z0-9_]", "", (short_name or "").strip())
        if not sname or client is None:
            return {"ok": False, "error": "Нужен short_name стикерпака"}
        lim = max(1, min(200, int(limit or 200)))
        cache_root.mkdir(parents=True, exist_ok=True)
        root_real = cache_root.resolve()
        dest_dir = root_real / sname[:64]
        if dest_dir.is_symlink():
            return {"ok": False, "error": "Refused symlink cache directory"}
        dest_dir.mkdir(parents=False, exist_ok=True)
        if dest_dir.resolve().parent != root_real:
            return {"ok": False, "error": "Cache path escapes root"}

        from telethon.tl.functions.messages import GetStickerSetRequest
        from telethon.tl.types import DocumentAttributeSticker, InputStickerSetShortName

        try:
            res_ss = await client(GetStickerSetRequest(stickerset=InputStickerSetShortName(short_name=sname), hash=0))
        except Exception as e:
            return {"ok": False, "error": f"Не удалось загрузить стикерпак '{sname}': {e}"}

        dir_fd = os.open(str(dest_dir), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
        sem_dl = asyncio.Semaphore(10)

        def _safe_write(rel_name: str, payload: bytes) -> bool:
            try:
                st_f = os.stat(rel_name, dir_fd=dir_fd, follow_symlinks=False)
                if not (dest_dir / rel_name).is_symlink() and st_f.st_size > 0:
                    return True
            except FileNotFoundError:
                pass
            if (dest_dir / rel_name).is_symlink():
                return False
            return _atomic_write_in_dir(dir_fd, rel_name, payload)

        async def _dl_one(idx_d: int, doc: Any) -> Optional[dict[str, Any]]:
            mime = str(getattr(doc, "mime_type", "") or "").lower()
            alt = ""
            for a in (getattr(doc, "attributes", None) or []):
                if isinstance(a, DocumentAttributeSticker):
                    alt = str(getattr(a, "alt", "") or "")
            ext = "webp" if "webp" in mime else ("png" if "png" in mime else "webp")
            fname = f"st_{idx_d:03d}_{doc.id}.{ext}"
            fpath = dest_dir / fname
            try:
                already_ok = False
                try:
                    st_e = os.stat(fname, dir_fd=dir_fd, follow_symlinks=False)
                    if st_e.st_size > 0 and not fpath.is_symlink():
                        already_ok = True
                except FileNotFoundError:
                    pass
                if not already_ok:
                    async with sem_dl:
                        if "webp" in mime or "png" in mime or "jpeg" in mime:
                            raw = await client.download_media(doc, file=bytes)
                        else:
                            thumbs = getattr(doc, "thumbs", None) or []
                            raw = await client.download_media(doc, file=bytes, thumb=-1) if thumbs else None
                    if raw:
                        already_ok = _safe_write(fname, raw)
                if already_ok:
                    return {
                        "index": idx_d,
                        "doc_id": int(doc.id),
                        "emoji": alt,
                        "mime": mime,
                        "filename": fname,
                        "abs_path": str(fpath),
                    }
            except Exception:
                return None
            return None

        try:
            docs = list(getattr(res_ss, "documents", None) or [])[:lim]
            raw_items = await asyncio.gather(*(_dl_one(idx, doc) for idx, doc in enumerate(docs, 1)))
            items_out = sorted([x for x in raw_items if x is not None], key=lambda x: int(x["index"]))
            title = str(getattr(res_ss.set, "title", "") or sname)
            total = int(getattr(res_ss.set, "count", len(items_out)) or len(items_out))
            try:
                manifest_bytes = json.dumps(
                    {"short_name": sname, "title": title, "total_in_pack": total, "stickers": items_out},
                    ensure_ascii=False,
                    indent=1,
                ).encode("utf-8")
                if not (dest_dir / "manifest.json").is_symlink():
                    _atomic_write_in_dir(dir_fd, "manifest.json", manifest_bytes)
            except Exception:
                pass
        finally:
            os.close(dir_fd)

        try:
            os.utime(dest_dir, None)
            await asyncio.to_thread(_prune_sticker_cache, root_real, max_packs=40)
        except Exception:
            pass
        return {
            "ok": True,
            "short_name": sname,
            "title": title,
            "total_in_pack": total,
            "downloaded": len(items_out),
            "cache_dir": str(dest_dir),
            "stickers": items_out,
        }

    async def deep_visual_search(
        self,
        *,
        client: Any,
        chat_id: int,
        query: str,
        on_image_text: str = "",
        media_kind: str = "all",
        precision: str = "strict",
        explicit_packs: Sequence[str] = (),
        workspace_dir: Optional[Path] = None,
        cache_root: Optional[Path] = None,
        vision_model: Optional[str] = None,
        max_packs: int = 5,
        max_total_stickers: int = 420,
        art_pipeline: Any = None,
        local_pack_items: Optional[list[dict[str, Any]]] = None,
        extra_media_candidates: Optional[list[dict[str, Any]]] = None,
        run_id: str = "",
        observation_context=None,
    ) -> dict[str, Any]:
        """One-call multi-pack + chat-photo parallel Vision contact-sheet search & multi-variant pixel judge!

        Never stops at the first match: scans ALL sheets across ALL relevant packs (e.g. both newer and
        more original sticker packs/variants), caches discovered bubble text in `media_ocr_index`,
        rejects caption-only decoys as `CAPTION_ONLY_TRAP`, runs a final high-res comparison judge,
        and copies all verified matches deterministically into `<workspace_dir>/found_refs/`.
        """
        t0 = time.monotonic()
        await self._ensure_schema()
        cid = int(chat_id)
        q = (query or "").strip()
        on_txt = (on_image_text or "").strip()
        want_stickers = media_kind in ("all", "sticker")
        want_photos = media_kind in ("all", "photo")
        prec_mode = str(precision or "strict").strip().lower()
        if prec_mode not in ("strict", "relaxed", "balanced"):
            prec_mode = "strict"

        if cache_root is None:
            db_p = getattr(self.db, "path", None)
            cache_root = (Path(db_p).parent / "sticker_packs") if db_p else Path("/tmp/slavik_sticker_packs")

        scanned_packs: list[dict[str, Any]] = []
        all_stickers: list[dict[str, Any]] = []  # each: pack_short, pack_title, index, doc_id, abs_path, bytes?
        photo_cands: list[dict[str, Any]] = list(extra_media_candidates or [])

        # 1. Discover & download ALL relevant sticker packs (full 1..200 each!)
        if want_stickers:
            if local_pack_items is not None:
                all_stickers.extend(local_pack_items)
            elif client is not None:
                disc = await self.discover_chat_sticker_packs(
                    client, cid, query=q, on_image_text=on_txt, max_packs=24
                )
                chosen_names: list[str] = []
                for ep in explicit_packs:
                    sn = re.sub(r"[^a-zA-Z0-9_]", "", str(ep or "").strip())
                    if sn and sn not in chosen_names:
                        chosen_names.append(sn)
                # Always pick ALL packs with direct name/title match (>= 100).
                # If we already found >= 2 direct title-matched character packs, add at most 1 fallback pack
                # (avoid wasting 200 Vision tiles on unrelated packs that merely appeared near a chat mention!).
                title_matched = [p for p in disc if int(p.get("relevance_score") or 0) >= 100]
                fallback_added = 0
                max_fallbacks = 1 if len(title_matched) >= 2 else 2
                for p in disc:
                    if len(chosen_names) >= max_packs:
                        break
                    sn = str(p["short_name"])
                    if sn in chosen_names:
                        continue
                    rel_sc = int(p.get("relevance_score") or 0)
                    if rel_sc >= 100:
                        chosen_names.append(sn)
                    elif fallback_added < max_fallbacks and (
                        bool(p.get("is_group_pack"))
                        or rel_sc >= 40
                        or (len(chosen_names) < 2 and int(p.get("count_in_chat") or 0) >= 3)
                    ):
                        chosen_names.append(sn)
                        fallback_added += 1
                if not chosen_names and disc:
                    chosen_names.append(str(disc[0]["short_name"]))

                dl_res = await asyncio.gather(
                    *(
                        self.download_sticker_pack_cached(client, sn, cache_root=cache_root, limit=200)
                        for sn in chosen_names[:max_packs]
                    ),
                    return_exceptions=True,
                )
                for dr in dl_res:
                    if isinstance(dr, BaseException) or not isinstance(dr, dict) or not dr.get("ok"):
                        continue
                    scanned_packs.append({
                        "short_name": dr["short_name"],
                        "title": dr["title"],
                        "total_in_pack": dr["total_in_pack"],
                        "downloaded": dr["downloaded"],
                    })
                    for st in (dr.get("stickers") or []):
                        if len(all_stickers) >= max_total_stickers:
                            break
                        all_stickers.append({
                            "pack_short": dr["short_name"],
                            "pack_title": dr["title"],
                            "index": int(st["index"]),
                            "doc_id": int(st["doc_id"]),
                            "emoji": st.get("emoji", ""),
                            "abs_path": st["abs_path"],
                            "filename": st["filename"],
                        })

        # 2. Also collect top chat photo/standalone-sticker candidates (catches BOTH real photos AND caption-only decoys!)
        if want_photos and client is not None and not extra_media_candidates:
            seen_mids: set[int] = set()
            cand_msgs: list[tuple[int, str]] = []
            if art_pipeline is not None:
                try:
                    vhits = await art_pipeline.find_chat_visual_refs(
                        client, cid, q or on_txt, media_kind="all", limit=4, download=False, min_prob=0.30,
                        include_self_generated=True, ref_type="any",
                    )
                    for h in vhits:
                        mid_h = int(h.get("msg_id") or 0)
                        if mid_h > 0 and mid_h not in seen_mids:
                            seen_mids.add(mid_h)
                            cand_msgs.append((mid_h, str(h.get("label") or "")))
                except Exception:
                    pass
            # Also search TG directly for distinctive bigrams of `on_image_text` to catch BOTH real photos AND caption-only traps!
            if on_txt:
                try:
                    on_w = [
                        w for w in re.findall(r"[а-яА-ЯёЁa-zA-Z0-9]{2,}", on_txt)
                        if w.lower() not in ("привет", "всем", "хай")
                    ]
                    phrases_to_try: list[str] = []
                    if len(on_w) >= 2:
                        phrases_to_try.append(f"{on_w[-2]} {on_w[-1]}")
                    if len(on_w) >= 3:
                        phrases_to_try.append(" ".join(on_w[:3]))
                    elif on_w:
                        phrases_to_try.append(" ".join(on_w))
                    for sp in phrases_to_try:
                        async for m in client.iter_messages(cid, search=sp, limit=12):
                            if m and m.media and int(m.id) not in seen_mids:
                                seen_mids.add(int(m.id))
                                cand_msgs.append((int(m.id), str(getattr(m, "raw_text", "") or "")[:200]))
                                if len(cand_msgs) >= 6:
                                    break
                        if len(cand_msgs) >= 6:
                            break
                except Exception:
                    pass
            if cand_msgs:
                try:
                    from telethon.tl.types import MessageMediaPhoto
                    tg_m = await client.get_messages(cid, ids=[mid for mid, _ in cand_msgs[:5]])
                    for (mid_c, lbl_c), m_obj in zip(cand_msgs[:5], tg_m or []):
                        media_o = getattr(m_obj, "media", None) if m_obj else None
                        if not media_o:
                            continue
                        raw_b: Optional[bytes] = None
                        if isinstance(media_o, MessageMediaPhoto):
                            raw_b = await client.download_media(m_obj, file=bytes)
                        else:
                            doc_o = getattr(media_o, "document", None)
                            if not doc_o:
                                continue
                            mime_o = str(getattr(doc_o, "mime_type", "") or "").lower()
                            size_o = int(getattr(doc_o, "size", 0) or 0)
                            if mime_o.startswith("image/") and size_o <= 8_000_000:
                                raw_b = await client.download_media(m_obj, file=bytes)
                            elif getattr(doc_o, "thumbs", None):
                                # Never download multi-megabyte videos/documents into RAM — use preview thumbnail only!
                                raw_b = await client.download_media(m_obj, file=bytes, thumb=-1)
                        if raw_b and len(raw_b) >= 512:
                            photo_cands.append({
                                "source_kind": "msg",
                                "msg_id": mid_c,
                                "label": f"chat_msg #{mid_c}",
                                "caption_text": str(getattr(m_obj, "raw_text", "") or lbl_c)[:300],
                                "bytes": raw_b,
                            })
                except Exception:
                    pass

        # 3. Parallel Vision Contact-Sheet Sweep across ALL downloaded stickers (20 tiles/sheet, NEVER stop at first match!)
        sheet_hits: list[dict[str, Any]] = []
        sticker_sheets = {}
        from .multimodal_turn import native, observe
        has_vision = self.llm is not None and hasattr(self.llm, "vision_describe")
        if all_stickers and (has_vision or native(observation_context)):
            sem_v = asyncio.Semaphore(6)
            batch_size = 20
            batches = [all_stickers[i : i + batch_size] for i in range(0, len(all_stickers), batch_size)]

            async def _scan_sheet(batch_idx: int, batch: list[dict[str, Any]]) -> list[dict[str, Any]]:
                def _load_and_build(items_b: list[dict[str, Any]]) -> tuple[bytes, list[int], list[dict[str, Any]]]:
                    blobs: list[bytes] = []
                    v_batch: list[dict[str, Any]] = []
                    for st in items_b:
                        raw = st.get("bytes")
                        if raw is None and st.get("abs_path") and Path(st["abs_path"]).is_file():
                            try:
                                raw = Path(st["abs_path"]).read_bytes()
                            except Exception:
                                raw = None
                        if raw:
                            blobs.append(raw)
                            v_batch.append({**st, "_bytes": raw})
                    if not blobs:
                        return b"", [], []
                    if len(blobs) == 1:
                        sb, vnums = build_contact_sheet_bytes(blobs, cols=1, thumb_size=280)
                    else:
                        from .reference_boards import contact_sheet
                        sb, sheet = contact_sheet(blobs, ids=[f"[{i+1}]" for i in range(len(blobs))])
                        vnums = [i+1 for i, tile in enumerate(sheet["tiles"]) if not tile.get("decode_error")]
                    return sb, vnums, v_batch

                sheet_bytes, valid_nums, valid_batch = await asyncio.to_thread(_load_and_build, batch)
                if not sheet_bytes or not valid_nums:
                    return []
                if native(observation_context):
                    sticker_sheets[batch_idx] = await observe(
                        observation_context, sheet_bytes, f"sheet:stickers/{batch_idx}", label=q)
                if not has_vision:
                    return []
                badge_desc = (
                    f"[{valid_nums[0]}]..[{valid_nums[-1]}]"
                    if len(valid_nums) == (valid_nums[-1] - valid_nums[0] + 1)
                    else ", ".join(f"[{n}]" for n in valid_nums)
                )
                if on_txt:
                    sprompt = (
                        f"Перед тобой контакт-лист из {len(valid_nums)} стикеров с номерами {badge_desc}.\n"
                        f"ЗАДАЧА: найди ВСЕ тайлы, у которых ПРЯМО НА КАРТИНКЕ (в облачке/надписи) есть текст, совпадающий, близкий или содержащий ключевые слова фразы: «{on_txt}»"
                        + (f" (персонаж/тема: «{q}»)" if q else "")
                        + ".\n"
                        "КРИТИЧЕСКИ ВАЖНО:\n"
                        "- НЕ останавливайся на первом совпадении! Если на листе 2 или больше похожих/одинаковых стикеров с этой фразой — верни ВСЕ!\n"
                        "- Включай exact (точная/почти точная фраза) и close (очень близкое приветствие/вариант), НЕ включай совершенно посторонние фразы.\n"
                        "- Верни СТРОГО валидный JSON-массив (или [] если на этом листе совпадений нет):\n"
                        '[{"tile": 1, "match_strength": "exact"|"close", "visible_text": "дословный текст на стикере", "style_note": "стиль/поза/детали"}].'
                    )
                else:
                    sprompt = (
                        f"Перед тобой контакт-лист из {len(valid_nums)} стикеров с номерами {badge_desc}.\n"
                        f"ЗАДАЧА: найди ВСЕ тайлы, которые лучше всего подходят под визуальный запрос: «{q}».\n"
                        "НЕ останавливайся на первом совпадении — верни до 4 лучших вариантов!\n"
                        'Верни СТРОГО валидный JSON-массив (или []): [{"tile": 1, "match_strength": "exact"|"close", "visible_text": "текст если есть", "style_note": "стиль/поза/детали"}].'
                    )
                async with sem_v:
                    ans = await self.llm.vision_describe(
                        sheet_bytes, mime_type="image/jpeg", prompt=sprompt, model=vision_model
                    )
                arr = _extract_json_array(ans)
                if not arr:
                    return []
                valid_set = set(valid_nums)
                out_b: list[dict[str, Any]] = []
                for item in arr:
                    if not isinstance(item, dict):
                        continue
                    tnum = _parse_tile_num(item.get("tile"))
                    if tnum in valid_set and 1 <= tnum <= len(valid_batch):
                        st_m = valid_batch[tnum - 1]
                        vtxt = str(item.get("visible_text") or "").strip()
                        snote = str(item.get("style_note") or "").strip()
                        strength = str(item.get("match_strength") or "close").strip().lower()
                        out_b.append({
                            "source_kind": "sticker_pack",
                            "pack_short": st_m["pack_short"],
                            "pack_title": st_m.get("pack_title", st_m["pack_short"]),
                            "sticker_index": int(st_m["index"]),
                            "doc_id": int(st_m["doc_id"]),
                            "abs_path": st_m.get("abs_path", ""),
                            "filename": st_m.get("filename", ""),
                            "label": f"pack:{st_m['pack_short']} #{st_m['index']} (doc_id={st_m['doc_id']})",
                            "visible_text_hint": vtxt,
                            "style_note_hint": snote,
                            "match_strength": strength,
                            "ocr_text": vtxt,
                            "bytes": st_m["_bytes"],
                        })
                return out_b

            sheet_results = await asyncio.gather(
                *(_scan_sheet(i, b) for i, b in enumerate(batches)),
                return_exceptions=True,
            )
            for idx_s, sr in enumerate(sheet_results):
                if isinstance(sr, list):
                    sheet_hits.extend(sr)
                elif isinstance(sr, BaseException):
                    log.warning("deep_visual_search sheet #%d failed: %s", idx_s + 1, sr)
        elif all_stickers:
            # Offline/unit-test deterministic fallback when no Vision LLM attached
            for st in all_stickers:
                ocr_h = str(st.get("ocr_text") or "")
                if on_txt and _text_overlap_ratio(on_txt, ocr_h) >= 0.5:
                    raw = st.get("bytes") or (Path(st["abs_path"]).read_bytes() if st.get("abs_path") and Path(st["abs_path"]).is_file() else b"")
                    if raw:
                        sheet_hits.append({
                            "source_kind": "sticker_pack",
                            "pack_short": st["pack_short"],
                            "pack_title": st.get("pack_title", st["pack_short"]),
                            "sticker_index": int(st["index"]),
                            "doc_id": int(st["doc_id"]),
                            "abs_path": st.get("abs_path", ""),
                            "filename": st.get("filename", ""),
                            "label": f"pack:{st['pack_short']} #{st['index']} (doc_id={st['doc_id']})",
                            "visible_text_hint": ocr_h,
                            "match_strength": "exact",
                            "ocr_text": ocr_h,
                            "bytes": raw,
                        })

        # Index discovered sticker bubble texts into `media_ocr_index` for instant future lookups!
        for sh in sheet_hits:
            if sh.get("visible_text_hint") and sh.get("doc_id"):
                try:
                    await self.index_media_record(
                        chat_id=cid,
                        source_kind="sticker_pack",
                        source_ref=f"{sh['pack_short']}:{sh['doc_id']}",
                        media_kind="sticker",
                        file_path=str(sh.get("abs_path") or ""),
                        ocr_text=str(sh.get("visible_text_hint") or ""),
                        visual_desc=str(sh.get("style_note_hint") or ""),
                    )
                except Exception:
                    pass

        # 4. Build deduplicated finalist list (ALL exact sticker hits + close hits + chat photos/decoys) for High-Res Judge!
        sheet_hits.sort(
            key=lambda x: (
                0 if x.get("match_strength") == "exact" else 1,
                -_text_overlap_ratio(on_txt or q, str(x.get("visible_text_hint") or "")),
                int(x.get("sticker_index") or 0),
            )
        )
        if on_txt and photo_cands:
            photo_cands.sort(key=lambda c: -_text_overlap_ratio(on_txt, str(c.get("caption_text") or "")))
        finalists: list[dict[str, Any]] = []
        seen_hashes: set[str] = set()
        # Dynamically fill all 8 tile slots: prioritize up to 6 stickers + 2 photos, then backfill from remaining pool!
        pool_ordered = sheet_hits[:6] + photo_cands[:2] + sheet_hits[6:8] + photo_cands[2:8]
        for cand in pool_ordered:
            raw = cand.get("bytes") or b""
            if not raw:
                continue
            h_sha = hashlib.sha256(raw).hexdigest()[:16]
            if h_sha in seen_hashes:
                continue
            seen_hashes.add(h_sha)
            finalists.append({**cand, "sha256_16": h_sha})
            if len(finalists) >= 8:
                break

        judged = await self.judge_candidates_pixels(
            candidates=finalists,
            target_character=q,
            required_on_image_text=on_txt,
            model=vision_model,
        )
        exact_matches = list(judged.get("exact_matches") or [])
        rejected = list(judged.get("rejected") or [])
        if prec_mode == "relaxed" and not exact_matches and rejected:
            # In relaxed mode, promote close non-trap visual candidates when strict exact match was empty
            promoted = [
                r for r in rejected
                if str(r.get("verdict") or "").upper() not in ("CAPTION_ONLY_TRAP", "REJECT", "UNRELATED")
            ]
            if promoted:
                exact_matches = promoted[:4]
                promoted_ids = {id(x) for x in exact_matches}
                rejected = [r for r in rejected if id(r) not in promoted_ids]
        # Deterministic CAPTION_ONLY_TRAP upgrade: if a chat message's Telegram caption matched `on_image_text`
        # but the pixel-only judge found NO matching text on the actual pixels, tag it as CAPTION_ONLY_TRAP!
        if on_txt:
            for r in rejected:
                if (
                    r.get("source_kind") == "msg"
                    and r.get("verdict") != "CAPTION_ONLY_TRAP"
                    and _text_overlap_ratio(on_txt, str(r.get("caption_text") or "")) >= 0.45
                    and _text_overlap_ratio(on_txt, str(r.get("visible_text") or "")) < 0.45
                ):
                    r["verdict"] = "CAPTION_ONLY_TRAP"
                    r["reason"] = "Текст есть только в подписи Telegram, а на самих пикселях картинки его нет (обманка)."
        sheet_bytes_final = judged.get("sheet_bytes") or b""
        comparison = None
        if sheet_bytes_final and observation_context is not None:
            comparison = await observe(observation_context, sheet_bytes_final, "sheet:finalists", label=q)

        # 5. Deterministically copy ALL verified exact_matches + comparison sheet into `/workspace/found_refs/` (or isolated per-call subdir)!
        comparison_ws_path = ""
        if workspace_dir is not None:
            ws_real = workspace_dir.resolve()
            base_dir = ws_real / "found_refs"
            safe_run = re.sub(r"[^a-zA-Z0-9_-]", "", str(run_id or ""))[:24]
            if not base_dir.is_symlink():
                base_dir.mkdir(parents=False, exist_ok=True)
                if base_dir.resolve().parent == ws_real:
                    if safe_run:
                        # Prune only older isolated search dirs beyond the 6 most recent so concurrent/recent searches never wipe each other!
                        try:
                            old_runs = sorted(
                                [p for p in base_dir.iterdir() if p.is_dir() and not p.is_symlink() and p.name.startswith("s_")],
                                key=lambda p: p.stat().st_mtime,
                                reverse=True,
                            )
                            for stale_d in old_runs[6:]:
                                shutil.rmtree(stale_d, ignore_errors=True)
                        except Exception:
                            pass
                        out_dir = base_dir / safe_run
                        if not out_dir.is_symlink():
                            out_dir.mkdir(parents=False, exist_ok=True)
                        ws_prefix = f"/workspace/found_refs/{safe_run}"
                    else:
                        out_dir = base_dir
                        ws_prefix = "/workspace/found_refs"
                    if not out_dir.is_symlink() and ws_real in out_dir.resolve().parents:
                        out_fd = os.open(
                            str(out_dir),
                            os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0),
                        )
                        try:
                            if not safe_run:
                                # Legacy flat mode: clean previous search exports in found_refs/
                                for old_f in out_dir.iterdir():
                                    if not old_f.is_symlink() and old_f.is_file() and (
                                        old_f.name == "_comparison_sheet.jpg" or old_f.name.startswith("ref_")
                                    ):
                                        try:
                                            os.unlink(old_f.name, dir_fd=out_fd)
                                        except Exception:
                                            pass
                            if sheet_bytes_final and not (out_dir / "_comparison_sheet.jpg").is_symlink():
                                if _atomic_write_in_dir(out_fd, "_comparison_sheet.jpg", sheet_bytes_final):
                                    comparison_ws_path = f"{ws_prefix}/_comparison_sheet.jpg"
                            by_sha = {f["sha256_16"]: f.get("bytes") for f in finalists}
                            for rank_i, em in enumerate(exact_matches, 1):
                                raw_m = by_sha.get(em.get("sha256_16"))
                                if not raw_m:
                                    continue
                                if em.get("source_kind") == "sticker_pack":
                                    safe_pk = re.sub(r"[^a-zA-Z0-9_-]", "_", str(em.get("pack_short") or "pack"))[:28]
                                    fname = f"ref_{rank_i:02d}_{safe_pk}_st{int(em.get('sticker_index') or 0):03d}_{int(em.get('doc_id') or 0)}.webp"
                                else:
                                    fname = f"ref_{rank_i:02d}_msg_{int(em.get('msg_id') or 0)}.jpg"
                                if not (out_dir / fname).is_symlink() and _atomic_write_in_dir(out_fd, fname, raw_m):
                                    em["workspace_path"] = f"{ws_prefix}/{fname}"
                        finally:
                            os.close(out_fd)

        elapsed_s = round(time.monotonic() - t0, 2)
        caption_traps = [r for r in rejected if r.get("verdict") == "CAPTION_ONLY_TRAP"]
        emit_event(
            "ref_deep_search",
            chat_id=cid,
            ok=True,
            echo_info=False,
            data={
                "query": q[:160],
                "on_image_text": on_txt[:160],
                "media_kind": media_kind,
                "packs_scanned": [p["short_name"] for p in scanned_packs],
                "stickers_scanned": len(all_stickers),
                "photos_checked": len(photo_cands),
                "finalists": len(finalists),
                "exact_matches_count": len(exact_matches),
                "exact_matches": [
                    {
                        "label": str(m.get("label") or "")[:80],
                        "visible_text": str(m.get("visible_text") or "")[:80],
                        "workspace_path": str(m.get("workspace_path") or ""),
                    }
                    for m in exact_matches[:6]
                ],
                "caption_traps_caught": len(caption_traps),
                "rejected_count": len(rejected),
                "ms": int(elapsed_s * 1000),
            },
        )
        return {
            "ok": True,
            "elapsed_s": elapsed_s,
            "scanned_packs": scanned_packs,
            "stickers_scanned": len(all_stickers),
            "photos_checked": len(photo_cands),
            "exact_matches": exact_matches,
            "rejected": rejected,
            "caption_traps_caught": caption_traps,
            "comparison_sheet_path": comparison_ws_path,
            **({"comparison": comparison} if comparison else {}),
            **({"sticker_sheets": [sticker_sheets[i] for i in sorted(sticker_sheets)]} if sticker_sheets else {}),
        }


async def _read_ref(executor, ref: str) -> tuple[int, bytes | None]:
    """Use the current chat's visibility/erasure checks and the existing workspace fence."""
    from .visual_fragments import load_source

    c = executor.ctx
    if ref.startswith("img#") and c.observation_store:
        return 0, c.observation_store.read(ref)
    kind, _, key = ref.partition(":")
    if kind == "vault" and key.isdigit():
        row = await c.db.get_media_item_for_chat(int(key), c.chat_id)
        if row and row.get("chat_id") == c.chat_id and row.get("file_path"):
            return 0, await asyncio.to_thread(Path(row["file_path"]).read_bytes)
    elif kind == "ws":
        _, raw = await asyncio.to_thread(executor._read_ws_file, key)
        return 0, raw
    else:
        mid = (key if kind == "msg" else ref).removeprefix("#")
        if mid.isdigit() and int(mid) > 0:
            return int(mid), await load_source(c, int(mid))
    return 0, None


async def reference_sheet(executor, hits, *, query=None, label=""):
    """Number tiles by their result position, including gaps for unavailable originals."""
    from .multimodal_turn import native, observe
    from .tool_domains.batch_helpers import build_labeled_contact_sheet

    if not hits or not native(executor.ctx):
        return None

    async def tile(n, hit):
        ref = f"vault:{hit['vault_id']}" if hit.get("vault_id") else f"msg:#{hit.get('msg_id')}"
        try:
            _, raw = await _read_ref(executor, ref)
            if raw and hit.get("box"):
                from .reverse_image_search import apply_image_crop
                x, y, right, bottom = hit["box"]
                crop = [v / 1000 for v in (x, y, right-x, bottom-y)]
                raw, _, _ = await asyncio.to_thread(apply_image_crop, raw, crop, upscale_small=False)
            return (f"{n} {ref}", raw) if raw else None
        except Exception:
            return None

    images = await asyncio.gather(*(tile(n, hit) for n, hit in enumerate(hits[:4], 1)))
    tiles = [im for im in images if im]
    if not tiles:
        return {"ok": False, "error": "Пиксели кандидатов недоступны"}
    if query:
        tiles.insert(0, ("Query", query))
    sheet = await asyncio.to_thread(build_labeled_contact_sheet, tiles, cell_size=(240, 240), max_cols=5)
    if sheet:
        return await observe(executor.ctx, sheet, "sheet:refs", label=" | ".join([label, *(t[0] for t in tiles)]).strip(" |"))
    return None


async def find_similar_references(executor, like_ref, crop=None, limit=6):
    from .reverse_image_search import apply_image_crop
    from .visual_fragments import similar

    mid, image = await _read_ref(executor, like_ref)
    if not image:
        return {"ok": False, "error": "Исходное изображение недоступно", "like_ref": like_ref}
    if crop is not None:
        image, _, _ = await asyncio.to_thread(apply_image_crop, image, crop, upscale_small=False)
    result = await similar(executor.ctx, mid, image, limit=limit)
    result.update(like_ref=like_ref, crop=crop)
    hits = result.get("candidates") or []
    executor.ctx.verified_msg_ids.update(int(h["msg_id"]) for h in hits)
    sheet = await reference_sheet(executor, hits, query=image, label=like_ref)
    if sheet:
        result["comparison"] = sheet
    return result
