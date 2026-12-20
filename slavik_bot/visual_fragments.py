"""Coarse colour/layout retrieval for illustrated characters. No face recognition."""
from __future__ import annotations

import asyncio
from io import BytesIO
import json


def _box(b):
    if not isinstance(b, (tuple, list)) or len(b) != 4:
        return False
    return all(type(n) is int for n in b) and 0 <= b[0] < b[2] <= 1000 and 0 <= b[1] < b[3] <= 1000


def fingerprints(image, boxes):
    from PIL import Image, ImageOps
    try:
        with Image.open(BytesIO(image)) as im:
            if im.width * im.height > 20_000_000:
                return {}
            im.draft("RGB", (1024, 1024))
            im.thumbnail((1024, 1024))
            rgb = ImageOps.exif_transpose(im).convert("RGB")
            result = {}
            for i, b in enumerate(boxes):
                if not _box(b):
                    continue
                x, y, w, h = [round(n * length / 1000) for n, length in zip(b, rgb.size * 2)]
                if w-x < 3 or h-y < 3:
                    continue
                patch = rgb.crop((x, y, w, h))
                small = patch.resize((6, 6), Image.Resampling.BOX)
                hist = patch.resize((32, 32)).histogram()
                bins = bytes(min(255, sum(hist[j:j+32]) // 4) for j in range(0, 768, 32))
                result[i] = (json.dumps(b), small.tobytes() + bins)
            return result
    except (OSError, ValueError, TypeError, Image.DecompressionBombError):
        return {}


def _rank(vec, rows, limit):
    def diff(row):
        delta = [abs(x-y) for x,y in zip(vec, row["descriptor"])]
        return round(sum(delta[:108])/108 + sum(delta[108:])/24, 2)

    out = []
    for row in sorted(rows, key=diff)[:limit]:
        hit = dict(row)
        hit.pop("descriptor")
        hit.update(distance=diff(row), box=json.loads(row["box"]))
        out.append(hit)
    return out


async def load_source(c, mid):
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
    msg = await c.client.get_messages(c.chat_id, ids=mid)
    if (not msg or msg.id != mid or msg.chat_id != c.chat_id or not msg.media
            or (msg.raw_text or "").strip() != (row["text"] or "").strip()):
        return None
    image, _ = await download_best_visual(c.client, msg, max_bytes=16_000_000)
    return image


async def similar(c, mid, image, box=None, limit=6):
    box = [0, 0, 1000, 1000] if box is None else box
    q = await asyncio.to_thread(fingerprints, image, [box]) if image else {}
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
    hits = await asyncio.to_thread(_rank, q[0][1], rows[:4000], min(max(int(limit), 1), 12))
    return dict(ok=True, box=box, compared=min(len(rows), 4000), truncated=len(rows)>4000,
                scope="Только записи с рамкой в этом чате. Старые текстовые наблюдения доступны в looks.",
                metric="Цвет и расположение пятен, меньше ближе. Проверь оригиналы и приметы.",
                candidates=hits)
