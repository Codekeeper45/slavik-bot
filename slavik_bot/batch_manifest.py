"""Indexed Python reports and separate, host-measured workspace observations."""
from __future__ import annotations

import asyncio
import json
import os
import stat
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from .work_state import identifier, refs, turn_work
from .work_store import WorkStore


def _file_size(root, path):
    # Walk relative to open directories. A concurrent rename/symlink swap must
    # never make the host stat a file outside the container's workspace.
    parts = path.split("/")
    if any(p in ("", ".", "..") for p in parts):
        return None
    flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
    fd = os.open(root, flags)
    try:
        for name in parts[:-1]:
            child = os.open(name, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        info = os.stat(parts[-1], dir_fd=fd, follow_symlinks=False)
        return info.st_size if stat.S_ISREG(info.st_mode) else None
    finally:
        os.close(fd)


@dataclass(slots=True)
class BatchManifest:
    title: str
    items: list[dict]

    @classmethod
    def create(cls, title, items):
        if not isinstance(title, str) or not isinstance(items, list) or not items:
            raise ValueError("invalid_batch")
        rows = {}
        for index, raw in enumerate(items, 1):
            item = raw if isinstance(raw, dict) else {"item_id": raw}
            key = identifier(item.get("item_id", item.get("id")))
            if key in rows:
                raise ValueError("duplicate_item_id")
            rows[key] = dict(item_id=key, index=index, status="pending", attempt=0,
                             input_refs=refs(item.get("input_refs", [])), output_refs=[], metrics={}, error_code=None)
        return cls(title, list(rows.values()))

    def record_many(self, records):
        if not isinstance(records, list) or not records:
            raise ValueError("invalid_records")
        by_id = {i["item_id"]: i for i in self.items}
        for record in records:
            if not isinstance(record, dict) or record.keys() - {"item_id", "status", "output_refs", "metrics", "error_code"}:
                raise ValueError("invalid_record")
            item = by_id.get(identifier(record.get("item_id")))
            if not item:
                raise ValueError("unknown_item_id")
            status = record.get("status")
            if status not in ("pending", "in_progress", "completed", "failed", "blocked", "cancelled"):
                raise ValueError("invalid_batch_status")
            metrics, error, outputs = record.get("metrics"), record.get("error_code"), record.get("output_refs")
            if metrics is not None and not isinstance(metrics, dict):
                raise ValueError("invalid_metrics")
            if error is not None and not isinstance(error, str):
                raise ValueError("invalid_error_code")
            patch = dict(status=status, attempt=item["attempt"] + 1)
            if "metrics" in record and metrics is not None:
                patch["metrics"] = metrics
            if "output_refs" in record and outputs is not None:
                patch["output_refs"] = refs(outputs)
            if "error_code" in record:
                patch["error_code"] = error
            elif status == "completed":
                patch["error_code"] = None
            item.update(patch)

    def observe(self, root: Path, artifacts_dir: Path | None = None):
        files, missing = {}, []
        mounts = {"/workspace/": root}
        if artifacts_dir is not None:
            mounts["/artifacts/"] = artifacts_dir
        paths = dict.fromkeys(ref for item in self.items for ref in item["output_refs"]
                              if ref.startswith(tuple(mounts)))
        for path in paths:
            try:
                mount = next(prefix for prefix in mounts if path.startswith(prefix))
                size = _file_size(mounts[mount], path[len(mount):])
            except (OSError, ValueError):
                size = None
            if size is None:
                missing.append(path)
            else:
                files[path] = size
        failed = [i["index"] for i in self.items if i["status"] == "failed"]
        absent = [i["index"] for i in self.items if i["status"] not in ("completed", "failed")]
        summary = dict(checked_at=time.time(), expected=len(self.items), completed=sum(i["status"] == "completed" for i in self.items),
                       failed=failed, missing_indices=absent, verified_files=len(files), missing_file_count=len(missing))
        return summary, files, missing


async def batch_rpc(ctx, method, args, workspace, artifacts_dir=None):
    work = turn_work(ctx)
    store = WorkStore(ctx.db, work.scope)
    writing = method != "batch_status"
    if method == "batch_create":
        pid = args.get("plan_id", "")
        if not isinstance(pid, str):
            raise ValueError("invalid_plan_id")
        bid, revision = "B-" + uuid.uuid4().hex[:16], 0
        batch = BatchManifest.create(args.get("title", ""), args.get("items"))
    else:
        bid = args.get("batch_id")
        row = await store.batch(bid)
        pid, revision, updated = row["plan_id"], row["revision"], row["updated_at"]
        raw = json.loads(row["manifest_json"])
        batch = BatchManifest(raw["title"], raw["items"])
        if method == "batch_record":
            batch.record_many([{k: v for k, v in args.items() if k != "batch_id"}])
        elif method == "batch_record_many":
            batch.record_many(args.get("records"))
        elif writing:
            raise ValueError("unknown_batch_method")
    summary, files, missing = await asyncio.to_thread(batch.observe, workspace, artifacts_dir)
    manifest = dict(title=batch.title, items=batch.items, summary=summary,
                    host_verified_files=files, missing_files=missing)
    if writing:
        updated = await store.save_batch(bid, pid, revision, manifest, ctx)
        revision += 1
    fact = dict(batch_id=bid, plan_id=pid, revision=revision, updated_at=updated, **summary)
    if work.batches.get(bid, {}).get("revision", 0) <= revision:
        work.batches[bid] = fact
    result = dict(ok=True, id=bid, **fact, title=batch.title, host_verified_files=files, missing_files=missing)
    if not writing:
        result["items"] = batch.items
    return result
