"""ArtPipeline layer: ArtOriginals."""
from __future__ import annotations

from .art_base import (
    Optional,
    Path,
    _sniff_image_mime,
    asyncio,
    compute_dhash,
    log,
    os,
    time,
    uuid,
)
from .art_core import ArtCore


def unlink_original(directory: Path, chat_id: int, msg_id: int) -> None:
    for path in directory.glob(f"{int(chat_id)}_{int(msg_id)}.*"):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            log.warning("Cannot remove cached art original", exc_info=True)


class ArtOriginals(ArtCore):
    @staticmethod
    def _original_expired(path: Path, stat) -> bool:
        # Match Flight's DM/group retention. Cache hits refresh LRU, not the TTL.
        days = 14 if path.name.startswith("-") else 3
        return time.time() - stat.st_mtime > days * 86400

    def _art_orig_cache_dir(self) -> Path:
        dbp = getattr(self.settings, "db_path", None)
        if dbp is not None:
            return Path(dbp).parent / "art_originals"
        base = getattr(self.settings, "data_dir", None)
        root = Path(base) if base else Path("data")
        return root / "art_originals"

    def _save_art_original_sync(self, chat_id: int, msg_id: int, raw: bytes, mime: str) -> None:
        if not raw or len(raw) > self._art_orig_cache_max_bytes or int(msg_id or 0) <= 0:
            return
        ext = "png" if "png" in (mime or "").lower() else ("webp" if "webp" in (mime or "").lower() else "jpg")
        cdir = self._art_orig_cache_dir()
        cdir.mkdir(parents=True, exist_ok=True)
        # Remove any stale extension for same (chat_id, msg_id)
        prefix = f"{int(chat_id)}_{int(msg_id)}."
        for old in cdir.glob(f"{prefix}*"):
            try:
                old.unlink(missing_ok=True)
            except OSError:
                pass
        target = cdir / f"{prefix}{ext}"
        tmp = target.with_suffix(f".{ext}.tmp")
        tmp.write_bytes(raw)
        tmp.replace(target)
        # Enforce BOTH file-count cap and total-bytes cap (LRU by atime_ns, never evicting the just-written target)
        entries: list[tuple[int, int, Path]] = []
        total_b = 0
        for p in cdir.iterdir():
            if not p.is_file() or p.name.endswith(".tmp"):
                continue
            try:
                st = p.stat()
                if self._original_expired(p, st):
                    p.unlink(missing_ok=True)
                    continue
                entries.append((st.st_atime_ns, st.st_size, p))
                total_b += st.st_size
            except OSError:
                continue
        if len(entries) > self._art_orig_cache_max_files or total_b > self._art_orig_cache_max_bytes:
            entries.sort(key=lambda x: x[0])  # oldest first
            cur_n = len(entries)
            for _mt, sz, p in entries:
                if cur_n <= self._art_orig_cache_max_files and total_b <= self._art_orig_cache_max_bytes:
                    break
                if p == target:
                    continue
                try:
                    p.unlink(missing_ok=True)
                    cur_n -= 1
                    total_b -= sz
                except OSError:
                    pass

    def load_art_original_sync(self, chat_id: int, msg_id: int) -> Optional[tuple[bytes, str]]:
        if int(msg_id or 0) <= 0:
            return None
        cdir = self._art_orig_cache_dir()
        if not cdir.is_dir():
            return None
        prefix = f"{int(chat_id)}_{int(msg_id)}."
        for p in cdir.glob(f"{prefix}*"):
            if not p.is_file() or p.name.endswith(".tmp"):
                continue
            try:
                stat = p.stat()
                if self._original_expired(p, stat):
                    p.unlink(missing_ok=True)
                    continue
                raw = p.read_bytes()
                mime = _sniff_image_mime(raw)
                if raw and mime:
                    try:
                        os.utime(p, ns=(time.time_ns(), stat.st_mtime_ns))
                    except OSError:
                        pass
                    return raw, mime
            except OSError:
                continue
        return None

    def _art_deleted_archive_dir(self) -> Path:
        return self.vault_dir.parent / "art_originals_deleted"

    def _trim_deleted_originals_archive(self, ddir: Path, *, max_files: int = 25, max_bytes: int = 50 * 1024 * 1024) -> None:
        if not ddir.is_dir():
            return
        files: list[tuple[float, int, Path]] = []
        total = 0
        for p in ddir.iterdir():
            if not p.is_file():
                continue
            try:
                st = p.stat()
                files.append((st.st_mtime, st.st_size, p))
                total += st.st_size
            except OSError:
                continue
        files.sort(key=lambda x: x[0])
        while files and (len(files) > max_files or total > max_bytes):
            _, sz, oldest = files.pop(0)
            try:
                oldest.unlink(missing_ok=True)
                total -= sz
            except OSError:
                pass

    def purge_art_originals(self, chat_id: int, msg_ids: list[int]) -> int:
        cdir = self._art_orig_cache_dir()
        if not cdir.is_dir():
            return 0
        ddir = self._art_deleted_archive_dir()
        removed = 0
        for mid in msg_ids or ():
            if int(mid or 0) <= 0:
                continue
            for p in cdir.glob(f"{int(chat_id)}_{int(mid)}.*"):
                try:
                    ddir.mkdir(parents=True, exist_ok=True)
                    dst = ddir / f"{int(time.time())}_{p.name}"
                    p.replace(dst)
                    removed += 1
                except OSError:
                    try:
                        p.unlink(missing_ok=True)
                        removed += 1
                    except OSError:
                        pass
        if removed:
            self._trim_deleted_originals_archive(ddir)
        return removed

    async def _archive_generated_to_chat_gallery(
        self, chat_id: int, user_id: int, sent_msg_id: int, img_bytes: bytes, mime: str, title: str, tags: str, desc: str, kind: str = "photo"
    ) -> None:
        """Save generated art/sticker into THIS chat's isolated visual gallery (with dHash dedup + vector indexing)."""
        try:
            dh = await asyncio.to_thread(compute_dhash, img_bytes)
            if dh and await self.db.find_media_by_dhash(chat_id, dh):
                return
            cdir = self.vault_dir / f"chat_{int(chat_id)}"
            cdir.mkdir(parents=True, exist_ok=True)
            ext = "webp" if "webp" in mime else ("png" if "png" in mime else "jpg")
            fp = cdir / f"gen_{int(time.time())}_{uuid.uuid4().hex[:6]}.{ext}"
            await asyncio.to_thread(fp.write_bytes, img_bytes)
            vid = await self.db.save_media_item(
                chat_id=chat_id,
                source_msg_id=int(sent_msg_id or 0),
                media_kind=kind,
                title=title[:140],
                tags=tags[:240],
                note="Создано Славиком по запросу",
                vision_desc=desc[:500],
                file_path=str(fp),
                mime_type=mime,
                added_by=int(user_id or 0),
                dhash=dh,
                source_kind="generated",
                sender_name=self.settings.bot_name,
            )
            if self.vec_mem is not None and vid:
                await self.vec_mem.index_items([{
                    "chat_id": chat_id,
                    "thread_id": 0,
                    "kind": "vault",
                    "ref_id": int(vid),
                    "ts": time.time(),
                    "author": f"галерея #{vid} [{kind}]",
                    "text": f"{title} {tags} {desc}".strip(),
                }])
        except Exception as e:
            log.debug("archive_generated_to_chat_gallery skipped: %s", e)
