"""Fast metadata-based /workspace inventory and neutral diffing without full-tree rehashing."""
from __future__ import annotations

import hashlib
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_SKIP_DIRS = frozenset({".git", "__pycache__", ".pytest_cache", ".mypy_cache", "node_modules", ".venv", "_tmp", "tmp"})
_SKIP_EXACT = frozenset({".DS_Store", "Thumbs.db", ".last_chart.py", ".last_chart.py.tmp", "_last_chart.py"})
_SKIP_PREFIXES = (".tmp_", "tmp_", "_sheet_")
_SKIP_SUFFIXES = (".tmp", ".part")
_MAX_ENTRIES = 600


def _is_ephemeral(name: str) -> bool:
    return (
        not name
        or name in _SKIP_EXACT
        or name.startswith(".")
        or name.startswith(_SKIP_PREFIXES)
        or name.endswith(_SKIP_SUFFIXES)
    )


def _hash_fd_safe(dir_fd: int, name: str, expected_stat: os.stat_result, root_real: Path, max_bytes: int) -> str:
    if max_bytes <= 0 or expected_stat.st_size > max_bytes:
        return ""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(name, flags, dir_fd=dir_fd)
    try:
        actual = os.fstat(fd)
        if not stat.S_ISREG(actual.st_mode) or not os.path.samestat(expected_stat, actual):
            return ""
        proc_fd = Path(f"/proc/self/fd/{fd}")
        if proc_fd.exists():
            real = proc_fd.resolve()
            if real != root_real and root_real not in real.parents:
                return ""
        with os.fdopen(os.dup(fd), "rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest()
    except OSError:
        return ""
    finally:
        os.close(fd)


@dataclass(frozen=True, slots=True)
class WorkspaceEntry:
    path: str
    rel_path: str
    size: int
    mtime_ns: int
    ino: int = 0
    sha256: str = ""

    def to_dict(self) -> dict[str, Any]:
        row: dict[str, Any] = {
            "path": self.path,
            "rel_path": self.rel_path,
            "bytes": self.size,
            "mtime_ns": self.mtime_ns,
        }
        if self.sha256:
            row["sha256"] = self.sha256
        return row


@dataclass(frozen=True, slots=True)
class WorkspaceSnapshot:
    root: Path
    files: dict[str, WorkspaceEntry]
    total_bytes: int


@dataclass(frozen=True, slots=True)
class WorkspaceDiff:
    created: tuple[WorkspaceEntry, ...]
    modified: tuple[WorkspaceEntry, ...]
    removed: tuple[str, ...]
    available: tuple[WorkspaceEntry, ...]
    total_bytes: int

    @property
    def changed(self) -> bool:
        return bool(self.created or self.modified or self.removed)

    def to_dict(self) -> dict[str, Any]:
        return {
            "created": [e.to_dict() for e in self.created],
            "modified": [e.to_dict() for e in self.modified],
            "removed": list(self.removed),
            "available": [e.to_dict() for e in self.available],
            "total_bytes": self.total_bytes,
            "changed": self.changed,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> WorkspaceDiff:
        def _entry(d: dict[str, Any]) -> WorkspaceEntry:
            p = str(d.get("path") or "")
            rel = str(d.get("rel_path") or p.removeprefix("/workspace/"))
            return WorkspaceEntry(
                path=p,
                rel_path=rel,
                size=int(d.get("bytes", d.get("size", 0)) or 0),
                mtime_ns=int(d.get("mtime_ns") or 0),
                sha256=str(d.get("sha256") or ""),
            )

        avail = tuple(_entry(x) for x in (data.get("available") or ()) if isinstance(x, dict))
        return cls(
            created=tuple(_entry(x) for x in (data.get("created") or ()) if isinstance(x, dict)),
            modified=tuple(_entry(x) for x in (data.get("modified") or ()) if isinstance(x, dict)),
            removed=tuple(str(x) for x in (data.get("removed") or ()) if str(x)),
            available=avail,
            total_bytes=int(data.get("total_bytes") if data.get("total_bytes") is not None else sum(e.size for e in avail)),
        )


class WorkspaceInventory:
    """FD-safe metadata inventory of /workspace without full-tree rehashing on every step."""

    @staticmethod
    def snapshot(root: Path | str | None, *, hash_max_bytes: int = 0) -> WorkspaceSnapshot:
        if not root:
            return WorkspaceSnapshot(Path(), {}, 0)
        root_path = Path(root)
        try:
            st_root = os.lstat(root_path)
        except OSError:
            return WorkspaceSnapshot(root_path, {}, 0)
        if not stat.S_ISDIR(st_root.st_mode):
            return WorkspaceSnapshot(root_path, {}, 0)

        dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            root_fd = os.open(root_path, dir_flags)
        except OSError:
            return WorkspaceSnapshot(root_path, {}, 0)

        files: dict[str, WorkspaceEntry] = {}
        total_bytes = 0
        try:
            root_real = Path(f"/proc/self/fd/{root_fd}").resolve() if Path("/proc/self/fd").is_dir() else root_path.resolve()
        except OSError:
            os.close(root_fd)
            return WorkspaceSnapshot(root_path, {}, 0)

        stack: list[tuple[int, str, int]] = [(root_fd, "", 0)]
        while stack:
            cur_fd, rel_prefix, depth = stack.pop()
            try:
                names = sorted(os.listdir(cur_fd))
                for name in names:
                    if len(files) >= _MAX_ENTRIES:
                        break
                    if _is_ephemeral(name):
                        continue
                    try:
                        st = os.stat(name, dir_fd=cur_fd, follow_symlinks=False)
                    except OSError:
                        continue
                    mode = st.st_mode
                    if stat.S_ISLNK(mode):
                        continue
                    rel = f"{rel_prefix}/{name}" if rel_prefix else name
                    if stat.S_ISDIR(mode):
                        if depth >= 6 or name in _SKIP_DIRS:
                            continue
                        try:
                            child_fd = os.open(name, dir_flags, dir_fd=cur_fd)
                        except OSError:
                            continue
                        stack.append((child_fd, rel, depth + 1))
                    elif stat.S_ISREG(mode):
                        cpath = f"/workspace/{rel}"
                        digest = _hash_fd_safe(cur_fd, name, st, root_real, hash_max_bytes) if hash_max_bytes > 0 else ""
                        files[cpath] = WorkspaceEntry(
                            path=cpath,
                            rel_path=rel,
                            size=int(st.st_size),
                            mtime_ns=int(st.st_mtime_ns),
                            ino=int(st.st_ino),
                            sha256=digest,
                        )
                        total_bytes += int(st.st_size)
            except OSError:
                pass
            finally:
                os.close(cur_fd)

        return WorkspaceSnapshot(root_real, files, total_bytes)

    @staticmethod
    def diff(
        before: WorkspaceSnapshot | None,
        after: WorkspaceSnapshot,
        *,
        hash_changed_max_bytes: int = 0,
    ) -> WorkspaceDiff:
        prev = before.files if before is not None else {}
        curr = after.files

        def _maybe_hash(entry: WorkspaceEntry) -> WorkspaceEntry:
            if entry.sha256 or hash_changed_max_bytes <= 0 or entry.size > hash_changed_max_bytes:
                return entry
            if not after.root or not str(after.root):
                return entry
            parts = [p for p in entry.rel_path.split("/") if p]
            if not parts or any(p in (".", "..") for p in parts):
                return entry
            dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
            try:
                fd = os.open(after.root, dir_flags)
            except OSError:
                return entry
            try:
                for seg in parts[:-1]:
                    child = os.open(seg, dir_flags, dir_fd=fd)
                    os.close(fd)
                    fd = child
                st = os.stat(parts[-1], dir_fd=fd, follow_symlinks=False)
                if not stat.S_ISREG(st.st_mode):
                    return entry
                digest = _hash_fd_safe(fd, parts[-1], st, after.root, hash_changed_max_bytes)
                if not digest:
                    return entry
                return WorkspaceEntry(
                    path=entry.path,
                    rel_path=entry.rel_path,
                    size=entry.size,
                    mtime_ns=entry.mtime_ns,
                    ino=entry.ino,
                    sha256=digest,
                )
            except OSError:
                return entry
            finally:
                os.close(fd)

        created_list: list[WorkspaceEntry] = []
        modified_list: list[WorkspaceEntry] = []
        for path, entry in curr.items():
            old = prev.get(path)
            if old is None:
                created_list.append(_maybe_hash(entry))
            elif (old.size, old.mtime_ns, old.ino) != (entry.size, entry.mtime_ns, entry.ino):
                updated = _maybe_hash(entry)
                if old.sha256 and updated.sha256 and old.sha256 == updated.sha256:
                    continue
                modified_list.append(updated)

        removed = tuple(sorted(p for p in prev if p not in curr))
        created = tuple(sorted(created_list, key=lambda e: (-e.mtime_ns, e.path)))
        modified = tuple(sorted(modified_list, key=lambda e: (-e.mtime_ns, e.path)))
        by_path = {e.path: e for e in (*created, *modified)}
        available = tuple(
            sorted((by_path.get(e.path, e) for e in curr.values()), key=lambda e: (-e.mtime_ns, e.path))
        )
        return WorkspaceDiff(
            created=created,
            modified=modified,
            removed=removed,
            available=available,
            total_bytes=after.total_bytes,
        )

    @staticmethod
    def describe(target: WorkspaceDiff | WorkspaceSnapshot | dict[str, Any] | None, *, limit: int = 12) -> str:
        if target is None:
            return ""
        ids = target.get("artifact_ids", {}) if isinstance(target, dict) else {}
        if isinstance(target, dict):
            diff = WorkspaceDiff.from_dict(target)
        elif isinstance(target, WorkspaceSnapshot):
            diff = WorkspaceInventory.diff(None, target)
        else:
            diff = target
        if not diff.changed and not diff.available:
            return ""

        cap = max(1, int(limit or 12))

        def _fmt_entries(entries: tuple[WorkspaceEntry, ...]) -> str:
            if not entries:
                return "0"
            shown = ", ".join(f"{ids.get(e.path, '')} {e.rel_path} ({e.size} B)".strip() for e in entries[:cap])
            more = f", +{len(entries) - cap}" if len(entries) > cap else ""
            return f"{len(entries)} [{shown}{more}]"

        def _fmt_removed(paths: tuple[str, ...]) -> str:
            if not paths:
                return "0"
            shown = ", ".join(p.removeprefix("/workspace/") for p in paths[:cap])
            more = f", +{len(paths) - cap}" if len(paths) > cap else ""
            return f"{len(paths)} [{shown}{more}]"

        parts = [
            f"created={_fmt_entries(diff.created)}",
            f"modified={_fmt_entries(diff.modified)}",
            f"removed={_fmt_removed(diff.removed)}",
            f"available={_fmt_entries(diff.available)} ({diff.total_bytes} B)",
        ]
        return "[WorkspaceInventory: " + "; ".join(parts) + "]"
