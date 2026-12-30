"""Project-local media. Only container paths and compact provenance cross the checkpoint."""
from __future__ import annotations

import asyncio
import hashlib
import json
import mimetypes
import os
import stat
import subprocess
import uuid
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from PIL import Image


@dataclass(frozen=True, slots=True)
class TelegramTarget:
    chat_id: int
    thread_id: int = 0
    reply_to: Optional[int] = None


@dataclass(frozen=True, slots=True)
class ProjectTarget:
    project_id: str
    workspace_dir: Path
    artifacts_dir: Path
    step_id: str = ""
    root_op_id: str = ""
    scope: Any = None


OutputTarget = TelegramTarget | ProjectTarget
delivery_artifacts = ContextVar("delivery_artifacts", default=())


def target_for(ctx) -> OutputTarget:
    return getattr(ctx, "output_target", None) or TelegramTarget(
        ctx.chat_id, ctx.delivery_topic, ctx.delivery_reply)


def project_path(workspace: Path, artifacts: Path, path: str) -> tuple[Path, Path]:
    """Resolve within exactly one mount. The other mount is not a traversal shortcut."""
    raw = str(path).strip()
    if "\0" in raw or ".." in Path(raw).parts:
        raise ValueError("Invalid project path")
    if not raw.startswith("/"):
        raw = "/workspace/" + raw
    mount, _, relative = raw[1:].partition("/")
    root = {"workspace": workspace, "artifacts": artifacts}.get(mount)
    if not root or root.is_symlink() or root.parent.is_symlink():
        raise ValueError("Invalid project mount")
    root = root.resolve(strict=True)
    fp = root / relative
    if fp.resolve() != fp or not fp.is_relative_to(root):
        raise ValueError("Path escapes project mount")
    return fp, root


def _visible(path: Path):
    return all(p not in ("staging", "before") and not p.startswith((".", "tmp_"))
               and not p.endswith((".tmp", ".part", "_clips.json")) for p in path.parts)


def _media_info(stream, mime):
    if mime.startswith("image/"):
        try:
            with Image.open(stream) as im:
                return dict(width=im.width, height=im.height, mime=im.get_format_mimetype())
        except (OSError, ValueError, Image.DecompressionBombError):
            return {}
    if mime.startswith(("video/", "audio/")):
        # Restrict the probe to this descriptor. No playlists, external paths or network.
        try:
            stream.seek(0)
            result = subprocess.run(
                ["ffprobe", "-v", "error", "-protocol_whitelist", "pipe",
                 "-show_entries", "format=duration:stream=width,height,duration", "-of", "json", "pipe:0"],
                stdin=stream, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=5, check=True)
            data = json.loads(result.stdout)
            info = {}
            for track in data.get("streams", []):
                if track.get("width"):
                    info.update(width=track["width"], height=track["height"])
                if track.get("duration"):
                    info["duration_sec"] = float(track["duration"])
            if data.get("format", {}).get("duration"):
                info["duration_sec"] = float(data["format"]["duration"])
            return info
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    return {}


def _kind(mime):
    category = mime.partition("/")[0]
    if category in ("image", "audio", "video"):
        return category
    if mime == "application/pdf":
        return "pdf"
    if mime in ("application/zip", "application/gzip", "application/x-tar",
                "application/x-7z-compressed", "application/vnd.rar"):
        return "archive"
    return "other" if mime == "application/octet-stream" else "document"


class ArtifactRegistry:
    def __init__(self, target: ProjectTarget, refs=()):
        self.target = target
        self._refs = {r["sha256"]: dict(r) for r in refs if r.get("sha256")}
        self._cache = {}
        self._lock = asyncio.Lock()
        self.revoked = False

    @property
    def refs(self):
        return list(self._refs.values())

    def overview(self):
        return [dict(path=r["container_path"], **{k: r[k] for k in (
            "artifact_id", "bytes", "kind", "producer", "width", "height", "duration_sec", "title", "voice_id"
        ) if k in r}) for r in self.refs if not r["delivered"]]

    def resolve(self, path):
        t = self.target
        if isinstance(path, Path) and path.is_absolute():
            for mount, root in (("artifacts", t.artifacts_dir), ("workspace", t.workspace_dir)):
                if path.is_relative_to(root):
                    path = f"/{mount}/{path.relative_to(root)}"
                    break
        fp, root = project_path(t.workspace_dir, t.artifacts_dir, str(path))
        if fp == root or not _visible(fp.relative_to(root)):
            raise ValueError("Not a project artifact")
        return fp, root

    def register_file(self, path, *, producer="python_repl", mime="", source_refs=(), **metadata):
        if self.revoked:
            raise asyncio.CancelledError()
        fp, root = self.resolve(path)
        rel = fp.relative_to(root).as_posix()
        mount = "workspace" if root == self.target.workspace_dir.resolve() else "artifacts"
        container = f"/{mount}/{rel}"
        st = fp.lstat()
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("Expected regular file")
        key = (st.st_ino, st.st_ctime_ns, st.st_size)
        cached = self._cache.get(container)
        if cached and cached[0] == key and cached[1] in self._refs:
            digest = cached[1]
        else:
            with os.fdopen(os.open(fp, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
                if not os.path.samestat(st, os.fstat(stream.fileno())) or Path(
                        f"/proc/self/fd/{stream.fileno()}").resolve() != fp:
                    raise ValueError("Project file changed during scan")
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
                if digest not in self._refs:
                    mime = mime or mimetypes.guess_type(fp.name)[0] or "application/octet-stream"
                    stream.seek(0)
                    details = _media_info(stream, mime)
                    mime = details.pop("mime", None) or mime
                    self._refs[digest] = dict(
                        artifact_id=digest[:24], producer=producer, kind=_kind(mime), mime=mime,
                        bytes=st.st_size, sha256=digest, step_id=self.target.step_id,
                        created_at=st.st_mtime, source_refs=list(source_refs), delivered=False,
                        delivered_intent_id="", delivered_msg_ids=[], **details)
            self._cache[container] = key, digest
        ref = self._refs[digest]
        if "container_path" not in ref or self._cache.get(ref["container_path"], (None, None))[1] != digest:
            ref.update(container_path=container, rel_path=rel)
        if producer != "python_repl" and ref["producer"] == "python_repl":
            ref.update(producer=producer, step_id=self.target.step_id)
        ref.update({k: v for k, v in metadata.items() if k in (
            "provider", "voice_id", "track_id", "title", "duration_sec", "job_id") and v is not None})
        return ref

    def write_artifact(self, filename, data, *, producer, **metadata):
        from .tool_domains._shared import safe_write_workspace
        if self.revoked:
            raise asyncio.CancelledError()
        if Path(filename).is_absolute():
            raise ValueError("Expected relative artifact name")
        fp, root = self.resolve("/artifacts/" + str(filename))
        safe_write_workspace(fp, data, root=root)
        return self.register_file(fp, producer=producer, **metadata)

    def scan(self, producer="python_repl"):
        seen = {}
        previous = set(self._refs)
        for root in (self.target.artifacts_dir, self.target.workspace_dir):
            for folder, dirs, files in os.walk(root, followlinks=False):
                base = Path(folder)
                dirs[:] = sorted(d for d in dirs if _visible(Path(d)) and not (base / d).is_symlink())
                for name in sorted(files):
                    fp = base / name
                    if not _visible(Path(name)) or fp.is_symlink():
                        continue
                    try:
                        ref = self.register_file(fp)
                        if ref["sha256"] not in previous:
                            ref["producer"] = producer
                    except (OSError, ValueError, RuntimeError):
                        continue
                    digest = ref["sha256"]
                    container = "/" + ("artifacts" if root == self.target.artifacts_dir else "workspace")
                    seen.setdefault(digest, []).append(f"{container}/{fp.relative_to(root)}")
        for digest, paths in seen.items():
            ref = self._refs[digest]
            if ref["container_path"] not in paths:
                ref.update(container_path=paths[0], rel_path=paths[0].split("/", 2)[2])
        self._refs = {d: self._refs[d] for d in seen}
        return self.refs


    async def run(self, fn, *args, **kwargs):
        # Drain disk I/O before rollback / erasure, even when cancellation races a write.
        async with self._lock:
            task = asyncio.create_task(asyncio.to_thread(fn, *args, **kwargs))
            try:
                return await asyncio.shield(task)
            except asyncio.CancelledError:
                await task
                raise


def registry_for(ctx) -> ArtifactRegistry:
    runtime = getattr(ctx, "project_runtime", None)
    if runtime:
        return runtime.registry
    target = ctx.output_target
    if not isinstance(target, ProjectTarget):
        raise ValueError("Missing project target")
    registry = getattr(ctx, "artifact_registry", None)
    if not registry or registry.target != target:
        registry = ctx.artifact_registry = ArtifactRegistry(target)
    return registry


def staged(ref):
    return dict(ok=True, staged_in_project=True, path=ref["container_path"], **ref)


async def stage_bytes(ctx, data, producer, suffix, *, filename="", **metadata):
    registry = registry_for(ctx)
    name = filename or f"{producer}_{uuid.uuid4().hex}{suffix}"
    ref = await registry.run(registry.write_artifact, name, data, producer=producer, **metadata)
    return staged(ref)
