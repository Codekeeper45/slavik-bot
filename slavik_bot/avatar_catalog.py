"""Turn-local avatar addresses and scoped, revocable static photo pixels."""
from __future__ import annotations

import asyncio
import inspect
import secrets
import time
import weakref
from collections import OrderedDict
from dataclasses import asdict, dataclass

from telethon import types
from telethon.errors import FloodWaitError

from .image_utils import _sniff_raw_image_mime
from .reference_boards import contact_sheet


@dataclass(frozen=True)
class AvatarRef:
    ref: str
    subject_user_id: int
    source_chat_id: int
    photo_id: int
    index: int
    uploaded_at: str
    is_current: bool
    has_video: bool
    width: int
    height: int
    availability: str


class AvatarUnavailable(ValueError):
    def __init__(self, reason="unavailable", **meta):
        self.fact = dict(availability="unavailable", reason=reason, **meta)
        super().__init__(str(self.fact))


_pixels = OrderedDict()
_catalogs = weakref.WeakSet()
_MAX_BYTES = 24 * 1024 * 1024
_cooldown = 0.0


def forget_user(chat_id, user_id):
    for key in list(_pixels):
        if key[1] == user_id and (not chat_id or key[0] == chat_id):
            del _pixels[key]
    for catalog in list(_catalogs):
        if not chat_id or catalog.scope_chat_id == chat_id:
            catalog.revoke(user_id)


def _static(photo):
    sizes = [s for s in getattr(photo, "sizes", ()) if isinstance(
        s, (types.PhotoSize, types.PhotoCachedSize, types.PhotoSizeProgressive))]
    return max(sizes, key=lambda s: s.w * s.h, default=None)


class AvatarCatalog:
    def __init__(self, client, scope_chat_id, resolver=None, privacy_epoch=0, *, project_runtime=None):
        self.project_runtime = project_runtime
        self.client = client
        self.scope_chat_id = int(scope_chat_id)
        self.resolver = resolver
        self.privacy_epoch = privacy_epoch
        self.pins = {}
        self._identity = {}
        self._indexed = {}
        self._epochs = {}
        self.cursors = {}
        self._seq = 0
        self._revoked = set()
        _catalogs.add(self)

    def revoke(self, uid):
        self._revoked.add(uid)
        self._identity.pop(uid, None)
        self._epochs.pop(uid, None)
        self._indexed = {k: v for k, v in self._indexed.items() if k[0] != uid}
        self.pins = {k: v for k, v in self.pins.items() if v.subject_user_id != uid}
        self.cursors = {k: v for k, v in self.cursors.items() if v[0] != uid}

    def _guard(self, uid):
        if uid in self._revoked:
            raise AvatarUnavailable("forgotten")
        if _cooldown > time.monotonic():
            raise AvatarUnavailable("flood_wait", retry_after=int(_cooldown - time.monotonic()) + 1)

    async def identity(self, user):
        uid, name, username = await self._identity_for(user)
        self._guard(uid)
        self._identity[uid] = (name, username)
        return uid, name, username

    async def _identity_for(self, user):
        user = str(user).strip()
        if user == "bot":
            me = await self.client.get_me()
            return int(me.id), getattr(me, "first_name", "") or "Славик", getattr(me, "username", "") or ""
        if self.resolver:
            try:
                return await self.resolver(user, strict_identity=user not in ("sender", "replied"))
            except (ValueError, LookupError) as exc:
                raise AvatarUnavailable("unresolved") from exc
        if user.isdecimal() and int(user) > 0:
            return int(user), user, ""
        raise AvatarUnavailable("unresolved")

    async def _photos(self, uid, offset, count):
        global _cooldown
        from .project_store import attach_project_sources
        await attach_project_sources(self.project_runtime, subjects=(uid,))
        self._guard(uid)
        try:
            opts = dict(offset=offset, limit=count)
            if inspect.getattr_static(self.client, "iter_profile_photos", None) is not None:
                result = self.client.iter_profile_photos(uid, **opts)
            elif inspect.getattr_static(self.client, "get_profile_photos", None) is not None:
                result = self.client.get_profile_photos(uid, **opts)
            else:
                raise AvatarUnavailable("history_unsupported")
            if inspect.isawaitable(result):
                result = await result
            photos = [p async for p in result] if hasattr(result, "__aiter__") else list(result)
            self._guard(uid)
            return photos
        except FloodWaitError as exc:
            _cooldown = time.monotonic() + exc.seconds
            raise AvatarUnavailable("flood_wait", retry_after=exc.seconds) from exc
        except AvatarUnavailable:
            raise
        except Exception as exc:
            raise AvatarUnavailable(type(exc).__name__) from exc

    def _pin(self, uid, photo, index):
        for ref in self.pins.values():
            if (uid, photo.id, index) == (ref.subject_user_id, ref.photo_id, ref.index):
                return ref
        self._seq += 1
        s = _static(photo)
        item = AvatarRef(f"A-{self._seq}", uid, self.scope_chat_id, photo.id, index,
                         str(getattr(photo, "date", "") or ""), index == 0, bool(getattr(photo, "video_sizes", None)),
                         s.w if s else 0, s.h if s else 0, "available" if s else "unavailable")
        self.pins[item.ref] = item
        return item

    async def _download(self, uid, photo):
        global _cooldown
        self._guard(uid)
        if uid not in self._epochs:
            epoch = self.privacy_epoch
            if callable(epoch):
                epoch = await epoch(self.scope_chat_id, uid)
                self._guard(uid)
            self._epochs[uid] = epoch
        key = (self.scope_chat_id, uid, photo.id, self._epochs[uid])
        size = _static(photo)
        if size is None:
            _pixels.pop(key, None)
            raise AvatarUnavailable("no_static_size", photo_id=photo.id)
        if key in _pixels:
            _pixels.move_to_end(key)
            return _pixels[key]
        # Telethon accepts progressive sizes by their static type code only.
        thumb = size.type if isinstance(size, types.PhotoSizeProgressive) else size
        try:
            raw = await self.client.download_media(photo, file=bytes, thumb=thumb)
        except FloodWaitError as exc:
            _cooldown = time.monotonic() + exc.seconds
            raise AvatarUnavailable("flood_wait", retry_after=exc.seconds) from exc
        except Exception as exc:
            raise AvatarUnavailable(type(exc).__name__, photo_id=photo.id) from exc
        self._guard(uid)
        if not raw or not _sniff_raw_image_mime(raw):
            raise AvatarUnavailable("invalid_static_photo", photo_id=photo.id)
        _pixels[key] = raw
        while len(_pixels) > 128 or sum(map(len, _pixels.values())) > _MAX_BYTES:
            _pixels.popitem(last=False)
        return raw

    async def page(self, user_ref="sender", limit=12, cursor="", *, sheet=False):
        uid, name, username = await self.identity(user_ref)
        limit = min(24, max(1, int(limit)))
        offset = 0
        if cursor:
            target, offset = self.cursors.get(cursor, (None, 0))
            if target != uid:
                raise AvatarUnavailable("invalid_cursor")
        photos = await self._photos(uid, offset, limit + 1)
        token = ""
        if len(photos) > limit:
            token = secrets.token_urlsafe(12)
            self.cursors[token] = (uid, offset + limit)
        items, blobs = [], []
        for index, photo in enumerate(photos[:limit], offset):
            item = asdict(self._pin(uid, photo, index))
            items.append(item)
            self._indexed[uid, index] = item["ref"]
            if sheet:
                try:
                    blobs.append(await self._download(uid, photo))
                except AvatarUnavailable as exc:
                    item.update(exc.fact)
                    blobs.append(b"")
        result = dict(subject_user_id=uid, name=name, username=username, items=items, next_cursor=token)
        if sheet and any(blobs):
            if len(blobs) == 1:
                return result, blobs[0]
            data, meta = await asyncio.to_thread(contact_sheet, blobs, ids=[i["ref"] for i in items])
            for item, tile in zip(items, meta["tiles"]):
                if "decode_error" in tile:
                    item.update(availability="unavailable", reason=tile["decode_error"])
            return result, data
        return result, b""

    async def list_avatars(self, user_ref="sender", limit=12, cursor=""):
        return (await self.page(user_ref, limit, cursor))[0]

    async def pinned(self, uid, photo_id, index=0):
        # A cache hit is never evidence that the user still exposes this photo.
        if index:
            at_index = await self._photos(uid, index, 1)
            if at_index and at_index[0].id == photo_id:
                return await self._resolved(uid, at_index[0], index)
        return (await self.pinned_many(uid, [photo_id]))[0]

    async def pinned_many(self, uid, photo_ids):
        pending = set(photo_ids)
        found = {}
        offset = 0
        while pending:
            photos = await self._photos(uid, offset, 24)
            for i, photo in enumerate(photos, offset):
                if photo.id in pending:
                    found[photo.id] = await self._resolved(uid, photo, i)
                    pending.remove(photo.id)
            if pending and len(photos) < 24:
                raise AvatarUnavailable(photo_id=next(iter(pending)), subject_user_id=uid)
            offset += len(photos)
        return [found[pid] for pid in photo_ids]

    async def _resolved(self, uid, photo, index):
        meta = asdict(self._pin(uid, photo, index))
        if uid in self._identity:
            meta["name"], meta["username"] = self._identity[uid]
        raw = await self._download(uid, photo)
        return uid, photo.id, raw, _sniff_raw_image_mime(raw), meta

    async def resolve(self, ref):
        addr = str(ref).removeprefix("avatar:")
        if addr.startswith("A-") and addr[2:].isdigit():
            pin = self.pins.get(addr)
            if not pin:
                raise AvatarUnavailable(ref=addr)
            result = await self.pinned(pin.subject_user_id, pin.photo_id, pin.index)
            result[-1]["ref"] = addr
            return result
        user, sep, suffix = addr.partition("/")
        if suffix == "all":
            page, raw = await self.page(user, sheet=True)
            if not raw:
                raise AvatarUnavailable()
            return page["subject_user_id"], None, raw, _sniff_raw_image_mime(raw), page
        if not user or (sep and not suffix.isdecimal()):
            raise AvatarUnavailable("invalid_address")
        uid, _, _ = await self.identity(user)
        index = int(suffix or 0)
        if sep and (uid, index) in self._indexed:
            return await self.resolve(self._indexed[uid, index])
        photos = await self._photos(uid, index, 1)
        if not photos:
            raise AvatarUnavailable(index=index, subject_user_id=uid)
        result = await self._resolved(uid, photos[0], index)
        if sep:
            self._indexed[uid, index] = result[-1]["ref"]
        return result


def catalog_for(executor):
    c = executor.ctx
    if getattr(c, "avatar_catalog", None) is None:
        epoch = getattr(getattr(c, "memory_engine", None), "get_memory_epoch", (0, 0))
        c.avatar_catalog = AvatarCatalog(c.client, c.chat_id, executor._resolve_user, epoch,
                                         project_runtime=getattr(c, "project_runtime", None))
    return c.avatar_catalog


async def art_avatar(executor, address):
    """Serialize only source IDs for background jobs (never bytes or Telegram access hashes)."""
    catalog = catalog_for(executor)
    uid, photo_id, _, _, meta = await catalog.resolve(address)
    return dict(kind="avatar", user_id=uid, photo_id=photo_id, source_chat_id=catalog.scope_chat_id,
                name=meta.get("name") or str(uid), username=meta.get("username", ""),
                index=meta.get("index", 0), gallery=[(v["photo_id"], v["ref"]) for v in meta.get("items", [])])


async def load_avatar(catalog, entry):
    uid = int(entry["user_id"])
    gallery = entry.get("gallery")
    if gallery:
        items = await catalog.pinned_many(uid, [pid for pid, _ in gallery])
        blobs = [item[2] for item in items]
        if len(blobs) == 1:
            return blobs[0], _sniff_raw_image_mime(blobs[0])
        sheet, _ = await asyncio.to_thread(contact_sheet, blobs, ids=[label for _, label in gallery])
        return sheet, "image/jpeg"
    return (await catalog.pinned(uid, entry["photo_id"], entry.get("index", 0)))[2:4]
