"""Multimodal visual fragment retrieval for illustrated characters (Gemini Embedding 2 + RGB fallback).

Stores 256d L2-normalized float32 embeddings tagged with ``b"GE2:"`` when Google GenAI keys are
configured, and seamlessly falls back to coarse 6x6 RGB + 24-bin histogram descriptors offline.
"""
from __future__ import annotations

import asyncio
import base64
from io import BytesIO
import json
import logging
import math
import struct

import httpx

log = logging.getLogger("slavik.visual_fragments")
_GE2_MAGIC = b"GE2:"
_GE2_DIM = 256


def _box(b):
    if not isinstance(b, (tuple, list)) or len(b) != 4:
        return False
    return all(type(n) is int for n in b) and 0 <= b[0] < b[2] <= 1000 and 0 <= b[1] < b[3] <= 1000


def _crop_patches(image, boxes):
    from PIL import Image, ImageOps
    try:
        with Image.open(BytesIO(image)) as im:
            if im.width * im.height > 20_000_000:
                return {}
            im.draft("RGB", (1024, 1024))
            im.thumbnail((1024, 1024))
            rgb = ImageOps.exif_transpose(im).convert("RGB")
            out = {}
            for i, b in enumerate(boxes):
                if not _box(b):
                    continue
                x, y, w, h = [round(n * length / 1000) for n, length in zip(b, rgb.size * 2)]
                if w - x < 3 or h - y < 3:
                    continue
                patch = rgb.crop((x, y, w, h))
                small = patch.resize((6, 6), Image.Resampling.BOX)
                hist = patch.resize((32, 32)).histogram()
                bins = bytes(min(255, sum(hist[j:j + 32]) // 4) for j in range(0, 768, 32))
                buf = BytesIO()
                p_emb = patch.copy()
                p_emb.thumbnail((384, 384))
                p_emb.save(buf, format="PNG")
                out[i] = (json.dumps(b), small.tobytes() + bins, buf.getvalue())
            return out
    except (OSError, ValueError, TypeError, Image.DecompressionBombError):
        return {}


def fingerprints(image, boxes):
    patches = _crop_patches(image, boxes)
    return {i: (box_j, desc) for i, (box_j, desc, _png) in patches.items()}


_GE2_KEY_TURN = 0


async def _embed_ge2_png(png_bytes: bytes, api_keys: tuple[str, ...]) -> bytes | None:
    global _GE2_KEY_TURN
    if not api_keys or not png_bytes:
        return None
    b64 = base64.b64encode(png_bytes).decode("ascii")
    payload = {
        "content": {"parts": [{"inline_data": {"mime_type": "image/png", "data": b64}}]},
        "outputDimensionality": _GE2_DIM,
    }
    n_keys = len(api_keys)
    start = _GE2_KEY_TURN % n_keys
    _GE2_KEY_TURN = (start + 1) % n_keys
    max_tries = min(n_keys, 5)
    async with httpx.AsyncClient(timeout=12.0) as client:
        for off in range(max_tries):
            key = api_keys[(start + off) % n_keys]
            try:
                url = "https://generativelanguage.googleapis.com/v1beta/models/gemini-embedding-2:embedContent"
                r = await client.post(url, headers={"x-goog-api-key": key}, json=payload)
                if r.status_code != 200:
                    continue
                vals = ((r.json() or {}).get("embedding") or {}).get("values") or []
                if len(vals) != _GE2_DIM:
                    continue
                norm = math.sqrt(sum(float(v) * float(v) for v in vals)) or 1.0
                unit = [float(v) / norm for v in vals]
                return _GE2_MAGIC + struct.pack(f"<{_GE2_DIM}f", *unit)
            except Exception as exc:
                log.debug("gemini-embedding-2 patch failed: %s", type(exc).__name__)
                continue
    return None


async def fingerprints_async(image, boxes, *, api_keys: tuple[str, ...] = ()):
    """Compute fragment descriptors using Gemini Embedding 2 when keys exist, else RGB fallback."""
    patches = await asyncio.to_thread(_crop_patches, image, boxes)
    if not patches:
        return {}
    result = {}
    for i, (box_j, rgb_desc, png_bytes) in patches.items():
        vec = await _embed_ge2_png(png_bytes, api_keys) if api_keys else None
        result[i] = (box_j, vec if vec is not None else rgb_desc)
    return result


def _distance(vec: bytes, other: bytes) -> float:
    if vec.startswith(_GE2_MAGIC) and other.startswith(_GE2_MAGIC) and len(vec) == len(other):
        a = struct.unpack(f"<{_GE2_DIM}f", vec[len(_GE2_MAGIC):])
        b = struct.unpack(f"<{_GE2_DIM}f", other[len(_GE2_MAGIC):])
        cos = sum(x * y for x, y in zip(a, b))
        return round(max(0.0, 1.0 - cos), 4)
    if vec.startswith(_GE2_MAGIC) != other.startswith(_GE2_MAGIC):
        return 999.0
    delta = [abs(x - y) for x, y in zip(vec, other)]
    return round(sum(delta[:108]) / 108 + sum(delta[108:]) / 24, 2)


def _rank(vec, rows, limit):
    is_ge2 = vec.startswith(_GE2_MAGIC)
    compatible = [r for r in rows if r["descriptor"].startswith(_GE2_MAGIC) == is_ge2]
    if not compatible:
        compatible = list(rows)
    scored = [(_distance(vec, row["descriptor"]), row) for row in compatible]
    scored.sort(key=lambda pair: pair[0])
    out = []
    for dist, row in scored[:limit]:
        hit = dict(row)
        hit.pop("descriptor")
        hit.update(distance=dist, box=json.loads(row["box"]), metric=("ge2_cosine" if is_ge2 else "rgb_l1"))
        out.append(hit)
    return out


async def load_source(c, mid):
    from .media_cache import get_cached_media, put_cached_media
    from .tool_domains._shared import download_best_visual
    row = await c.db.get_message_by_id(c.chat_id, mid)
    if not row or row["media_type"] not in ("фото", "photo", "картинка-файл", "стикер", "sticker"):
        return None
    if await c.db.is_user_ignored(row["sender_id"], row["sender_username"]):
        return None
    blocked = await (await c.db.conn.execute(
        """SELECT 1 FROM memory_source_state WHERE chat_id=? AND msg_id=?
           AND availability IN ('expired','erased') UNION ALL SELECT 1 FROM analysis_erasure
           WHERE chat_id IN (0,?) AND actor=? AND cutoff>=?""",
        (c.chat_id, mid, c.chat_id, row["sender_id"], row["ts"]))).fetchone()
    if blocked:
        return None
    cached = get_cached_media(c.chat_id, mid)
    if cached:
        return cached
    msg = await c.client.get_messages(c.chat_id, ids=mid)
    if not msg or msg.id != mid or msg.chat_id != c.chat_id or not msg.media:
        return None
    image, _ = await download_best_visual(c.client, msg, max_bytes=16_000_000)
    if image:
        put_cached_media(c.chat_id, mid, image)
    return image


async def similar(c, mid, image, box=None, limit=6):
    box = [0, 0, 1000, 1000] if box is None else box
    api_keys = tuple(getattr(getattr(c, "settings", None), "google_genai_api_keys", ()) or ())
    q = await fingerprints_async(image, [box], api_keys=api_keys) if image else {}
    if not q:
        return dict(ok=False, error="Проверь фото этого чата и box=[x1,y1,x2,y2] от 0 до 1000")
    sql = """SELECT f.msg_id,f.slug,f.box,f.descriptor,v.name,v.source_kind,v.appearance,
                    v.location,v.evidence,m.ts
             FROM visual_fragments f JOIN visual_sightings v USING(chat_id,msg_id,slug)
             JOIN messages m ON m.chat_id=f.chat_id AND m.msg_id=f.msg_id AND m.sender_id=v.source_user
             WHERE f.chat_id=? AND f.msg_id<>? AND v.subject_id=0
               AND NOT EXISTS (SELECT 1 FROM ignored_users i WHERE (m.sender_id>0 AND i.user_id=m.sender_id)
                    OR (length(m.sender_username)>0 AND lower(i.username)=lower(m.sender_username)))
               AND NOT EXISTS (SELECT 1 FROM memory_source_state s WHERE s.chat_id=m.chat_id
                    AND s.msg_id=m.msg_id AND s.availability IN ('expired','erased'))
               AND NOT EXISTS (SELECT 1 FROM analysis_erasure e WHERE e.chat_id IN (0,m.chat_id)
                    AND e.actor=m.sender_id AND m.ts<=e.cutoff)
             ORDER BY f.msg_id DESC LIMIT 4001"""
    async with c.db.ro_conn.execute(sql, (c.chat_id, mid)) as cur:
        rows = await cur.fetchall()
    q_vec = q[0][1]
    hits = await asyncio.to_thread(_rank, q_vec, rows[:4000], min(max(int(limit), 1), 12))
    metric = ("косинус Gemini Embedding 2 (меньше = ближе)" if q_vec.startswith(_GE2_MAGIC)
              else "цвет и расположение пятен (меньше = ближе)")
    return dict(ok=True, box=box, compared=min(len(rows), 4000), truncated=len(rows) > 4000,
                scope="Только записи с рамкой в этом чате. Старые текстовые наблюдения доступны в looks.",
                metric=metric + ". Проверь оригиналы и приметы.",
                candidates=hits)
