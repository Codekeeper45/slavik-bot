"""Hermetic Shadow Branch isolation, Time-Travel DB slicing, State Diff & 24h TTL GC.

Creates an isolated copy-on-write working branch under `data/shadow_branches/<run_id>/`:
  - `base.db`: atomic SQLite Online Backup of production `slavik.db` (zero lock contention).
  - `cases/<case>.db`: clean per-case copy so one test (e.g. `forget_me` / settings change)
    can NEVER pollute another test, and can optionally Time-Travel (`at_msg_id`) to the exact
    historical moment before a real failure occurred.
  - `artifacts/`: captured ShadowOutbox files (PNG, WebP, OGG, PDF, XLSX, MP4, GIF).
  - `media_vault/`: CoW destination for newly saved vault items (prod vault stays read-only).
  - `sandbox/`: isolated Docker workspace for `SandboxManager(container_prefix=...)`.
  - `logs/`: isolated `slavik_events.jsonl` so prod telemetry stays 100% untouched.

All branches carry a 24-hour TTL (`DEFAULT_BRANCH_TTL_HOURS = 24.0`) and are automatically
purged by `gc_expired_shadow_branches()` in `main.py`'s maintenance loop (or manually via CLI/UI).
"""
from __future__ import annotations

import json
import logging
import re
import shutil
import sqlite3
import subprocess
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

log = logging.getLogger("slavik.shadow_branch")

SHADOW_ROOT_NAME = "shadow_branches"
DEFAULT_BRANCH_TTL_HOURS = 24.0

# Tables tracked for per-case DB State Diff (proves what Slavik mutated inside the shadow branch)
_DIFF_TABLES: tuple[tuple[str, str], ...] = (
    ("memory_items", "id"),
    ("memory_edges", "id"),
    ("entity_aliases", "id"),
    ("media_vault", "id"),
    ("agenda", "id"),
    ("project_runs", "project_id"),
    ("visual_entities", "id"),
    ("skill_drafts", "id"),
    ("stickers", "doc_id"),
    ("chat_ignore", "id"),
)


def _safe_slug(raw: str, max_len: int = 48) -> str:
    s = re.sub(r"[^A-Za-z0-9._-]+", "_", str(raw or "")).strip("._-")
    return (s or "item")[:max_len]


def shadow_branches_root(base_data_dir: Path) -> Path:
    root = Path(base_data_dir).resolve() / SHADOW_ROOT_NAME
    root.mkdir(parents=True, exist_ok=True)
    return root


def _dir_size_bytes(path: Path) -> int:
    total = 0
    if not path.exists():
        return 0
    for p in path.rglob("*"):
        if p.is_file() and not p.is_symlink():
            try:
                total += p.stat().st_size
            except OSError:
                pass
    return total


def atomic_sqlite_backup(src_db: Path, dst_db: Path) -> None:
    """Create a consistent WAL-safe snapshot of `src_db` into `dst_db` without stopping the live bot."""
    src_db = Path(src_db).resolve()
    dst_db = Path(dst_db).resolve()
    dst_db.parent.mkdir(parents=True, exist_ok=True)
    if dst_db.exists():
        dst_db.unlink()
    # Use URI read-only mode when source exists so we never mutate or create WAL files in prod dir
    src_conn = sqlite3.connect(f"file:{src_db}?mode=ro", uri=True, timeout=15.0)
    try:
        dst_conn = sqlite3.connect(str(dst_db), timeout=15.0)
        try:
            # Disposable snapshot: avoid hundreds of thousands of per-page fsyncs on eMMC.
            dst_conn.execute("PRAGMA synchronous=OFF")
            dst_conn.execute("PRAGMA journal_mode=OFF")
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
    finally:
        src_conn.close()


@dataclass
class ShadowBranch:
    run_id: str
    root_dir: Path
    prod_data_dir: Path
    base_db_path: Path
    artifacts_dir: Path
    media_vault_dir: Path
    sandbox_root: Path
    cases_dir: Path
    created_at: float
    expires_at: float
    container_prefix: str
    meta: dict[str, Any] = field(default_factory=dict)

    @property
    def meta_path(self) -> Path:
        return self.root_dir / "branch_meta.json"

    @property
    def report_path(self) -> Path:
        return self.root_dir / "report.json"

    @property
    def examiner_pack_path(self) -> Path:
        return self.root_dir / "examiner_pack.md"

    @property
    def progress_path(self) -> Path:
        return self.root_dir / "progress.json"

    def write_meta(self, patch: Optional[dict[str, Any]] = None) -> None:
        if patch:
            self.meta.update(patch)
        payload = {
            "run_id": self.run_id,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "container_prefix": self.container_prefix,
            **self.meta,
        }
        self.meta_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")

    def write_progress(self, progress: dict[str, Any]) -> None:
        tmp = self.progress_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(progress, ensure_ascii=False, default=str), encoding="utf-8")
        tmp.replace(self.progress_path)

    def prepare_case_db(
        self,
        *,
        case_key: str,
        chat_id: int,
        context_mode: str = "at_tip",
        origin_msg_id: int = 0,
        origin_ts: Optional[float] = None,
        setup_messages: Optional[list[dict[str, Any]]] = None,
        chat_overrides: Optional[dict[str, Any]] = None,
        seed_memory: Optional[list[dict[str, Any]]] = None,
        seed_vault: Optional[list[dict[str, Any]]] = None,
        reset_quota_user_id: Optional[int] = None,
    ) -> dict[str, Any]:
        """Clone `base.db` into an isolated per-case DB and optionally time-travel or seed state."""
        case_db = self.cases_dir / f"{_safe_slug(case_key)}.db"
        # v9.6 Speed Engine: prefer instant CoW reflink clone when filesystem supports it (Btrfs/XFS), fallback to copy2
        _cloned_fast = False
        try:
            _rc_cp = subprocess.run(
                ["cp", "--reflink=auto", str(self.base_db_path), str(case_db)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=30,
            )
            _cloned_fast = (_rc_cp.returncode == 0 and case_db.is_file())
        except Exception:
            _cloned_fast = False
        if not _cloned_fast:
            shutil.copy2(self.base_db_path, case_db)
        conn = sqlite3.connect(str(case_db), timeout=15.0)
        conn.row_factory = sqlite3.Row
        origin_media_type = ""
        trimmed_msgs = 0
        trimmed_mem = 0
        seeded_msg_ids: list[int] = []
        try:
            # Host paths in a copied DB do not grant access to the live workspace.
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='work_artifacts'").fetchone():
                conn.execute("UPDATE work_artifacts SET root=''")
            # Ensure target chat exists in the shadow DB (for synthetic/offline tests or brand-new chats)
            row_c = conn.execute("SELECT chat_id, title FROM chats WHERE chat_id=?", (int(chat_id),)).fetchone()
            if not row_c:
                _c_cols = {r[1] for r in conn.execute("PRAGMA table_info(chats)").fetchall()}
                _ins = {"chat_id": int(chat_id), "title": f"Shadow Chat {chat_id}", "chat_type": "supergroup", "enabled": 1}
                for _opt in ("allow_voice", "allow_stickers", "allow_art", "allow_media"):
                    if _opt in _c_cols:
                        _ins[_opt] = 1
                _k = ", ".join(_ins.keys())
                _q = ", ".join("?" for _ in _ins)
                conn.execute(f"INSERT INTO chats({_k}) VALUES({_q})", tuple(_ins.values()))
            else:
                conn.execute("UPDATE chats SET enabled=1 WHERE chat_id=?", (int(chat_id),))

            if chat_overrides:
                cols = {r[1] for r in conn.execute("PRAGMA table_info(chats)").fetchall()}
                for k, v in chat_overrides.items():
                    if k in cols:
                        conn.execute(f"UPDATE chats SET {k}=? WHERE chat_id=?", (v, int(chat_id)))

            # Optional deterministic quota reset inside the isolated shadow copy (prevents flaky art/msg quota exhaustion from live prod usage)
            if reset_quota_user_id is not None and int(reset_quota_user_id) > 0:
                uid_q = int(reset_quota_user_id)
                for q_sql, q_params in (
                    ("DELETE FROM usage_daily WHERE chat_id=? AND user_id=?", (int(chat_id), uid_q)),
                    ("DELETE FROM usage_window WHERE chat_id=? AND user_id=?", (int(chat_id), uid_q)),
                    ("UPDATE chat_budget_daily SET msg_used=0, art_used=0, last_art_ts=0, warned_chat=0 WHERE chat_id=?", (int(chat_id),)),
                ):
                    try:
                        conn.execute(q_sql, q_params)
                    except sqlite3.Error:
                        pass

            # Mode 1: Time-Travel Pin (`at_msg_id`) — rewind this chat strictly before `origin_msg_id`
            if context_mode == "at_msg_id" and int(origin_msg_id or 0) > 0:
                om = conn.execute(
                    "SELECT ts,media_type FROM messages WHERE chat_id=? AND msg_id=?",
                    (int(chat_id), int(origin_msg_id)),
                ).fetchone()
                origin_media_type = str(om["media_type"] or "") if om else ""
                if origin_ts is None and om and om["ts"]:
                    origin_ts = float(om["ts"])
                cur = conn.execute(
                    "DELETE FROM messages WHERE chat_id=? AND (msg_id >= ? OR ts >= ?)",
                    (int(chat_id), int(origin_msg_id), origin_ts),
                )
                trimmed_msgs = cur.rowcount or 0
                # Remove later attachments as well: a vault id is independently addressable.
                # Retain original pixels from the triggering post for read-only visual replay.
                vault_cols = {r[1] for r in conn.execute("PRAGMA table_info(media_vault)")}
                if {"chat_id", "source_msg_id", "created_at"} <= vault_cols:
                    conn.execute(
                        "DELETE FROM media_vault WHERE chat_id=? AND (source_msg_id>? OR "
                        "(COALESCE(source_msg_id,0)=0 AND created_at>=?))",
                        (int(chat_id), int(origin_msg_id), origin_ts),
                    )
                from .history import rewind_sources, rewind_continuity, rewind_skills
                rewind_skills(conn, int(chat_id), int(origin_msg_id), origin_ts)
                rewind_continuity(conn, int(chat_id), int(origin_msg_id), origin_ts)
                rewind_sources(conn, int(chat_id), int(origin_msg_id), origin_ts)
                if origin_ts:
                    for tbl, chat_col, ts_col in (
                        ("memory_items", "scope_chat_id", "authored_at"),
                        ("memory_edges", "chat_id", "created_at"),
                        ("turn_traces", "chat_id", "ts"),
                    ):
                        try:
                            tcols = {r[1] for r in conn.execute(f"PRAGMA table_info({tbl})").fetchall()}
                            if chat_col in tcols and ts_col in tcols:
                                c2 = conn.execute(
                                    f"DELETE FROM {tbl} WHERE {chat_col}=? AND {ts_col} >= ?",
                                    (int(chat_id), origin_ts),
                                )
                                if tbl == "memory_items":
                                    trimmed_mem = c2.rowcount or 0
                        except sqlite3.Error:
                            pass

            # Current max msg_id in this chat
            mx_row = conn.execute("SELECT COALESCE(MAX(msg_id), 1000) FROM messages WHERE chat_id=?", (int(chat_id),)).fetchone()
            next_mid = int(mx_row[0] or 1000) + 1
            base_ts = (origin_ts - 60.0) if origin_ts else (time.time() - 60.0)

            # Seed optional setup messages (e.g., reference photos, speaker history, traps)
            for idx, sm in enumerate(setup_messages or ()):
                mid = int(sm.get("msg_id") or next_mid)
                if mid >= next_mid:
                    next_mid = mid + 1
                ts_val = float(sm.get("ts") or (base_ts + idx * 5.0))
                conn.execute(
                    """
                    INSERT OR REPLACE INTO messages(
                        chat_id, msg_id, sender_id, sender_name, sender_username,
                        text, media_type, media_desc, reply_to_msg_id, thread_id, is_bot, ts
                    ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        int(chat_id),
                        mid,
                        int(sm.get("sender_id") or 900000 + idx),
                        str(sm.get("sender_name") or "Участник"),
                        str(sm.get("sender_username") or ""),
                        str(sm.get("text") or ""),
                        str(sm.get("media_type") or ""),
                        str(sm.get("media_desc") or ""),
                        sm.get("reply_to_msg_id"),
                        int(sm.get("thread_id") or 0),
                        1 if sm.get("is_bot") else 0,
                        ts_val,
                    ),
                )
                seeded_msg_ids.append(mid)

            # Seed optional memory_items directly into shadow DB (using exact Memory 3.0 schema!)
            if seed_memory:
                mcols = {r[1] for r in conn.execute("PRAGMA table_info(memory_items)").fetchall()}
                if not mcols:
                    from ..memory_engine.schema import MEMORY3_DDL
                    conn.executescript(MEMORY3_DDL)
                    mcols = {r[1] for r in conn.execute("PRAGMA table_info(memory_items)").fetchall()}
                for smem in seed_memory:
                    if "statement" in mcols and "scope_chat_id" in mcols:
                        now_s = time.time() - 3600.0
                        raw_fam = str(smem.get("family") or "fact").lower()
                        fam = raw_fam if raw_fam in ("atomic", "situation", "portrait", "culture", "experience") else "atomic"
                        kind = str(smem.get("kind") or ("open_loop" if raw_fam == "open_loop" else "fact"))
                        fields = {
                            "series_id": f"shadow_seed_{uuid.uuid4().hex[:10]}",
                            "scope_chat_id": int(chat_id),
                            "origin_chat_id": int(chat_id),
                            "visibility_scope": "chat",
                            "share_scope": "local",
                            "family": fam,
                            "kind": kind,
                            "subject_user_id": int(smem.get("subject_user_id") or smem.get("subject_id") or smem.get("user_id") or 0),
                            "slot_key": str(smem.get("slot_key") or ""),
                            "statement": str(smem.get("statement") or ""),
                            "associative_cues": str(smem.get("associative_cues") or ""),
                            "provenance": str(smem.get("provenance") or "self_asserted"),
                            "authority_tier": int(smem.get("authority_tier") or smem.get("authority") or 2),
                            "status": str(smem.get("status") or "active"),
                            "confidence": float(smem.get("confidence") or 0.9),
                            "salience": int(smem.get("salience") or 6),
                            "authored_at": now_s,
                            "valid_from": now_s,
                            "recorded_at": now_s,
                            "modified_at": now_s,
                            "last_confirmed_at": now_s,
                            "last_verified_use_at": now_s,
                        }
                        use_cols = [k for k in fields if k in mcols]
                        placeholders = ",".join("?" for _ in use_cols)
                        conn.execute(
                            f"INSERT INTO memory_items({','.join(use_cols)}) VALUES({placeholders})",
                            tuple(fields[k] for k in use_cols),
                        )

            # Seed optional media_vault rows (pointing at a fixture file or synthetic image)
            if seed_vault:
                vcols = {r[1] for r in conn.execute("PRAGMA table_info(media_vault)").fetchall()}
                for sv in seed_vault:
                    fields = {
                        "chat_id": int(chat_id),
                        "title": str(sv.get("title") or "test_ref"),
                        "file_path": str(sv.get("file_path") or ""),
                        "media_type": str(sv.get("media_type") or "photo"),
                        "description": str(sv.get("description") or ""),
                        "source_msg_id": sv.get("source_msg_id"),
                        "created_at": time.time() - 1800.0,
                    }
                    use_cols = [k for k in fields if k in vcols]
                    placeholders = ",".join("?" for _ in use_cols)
                    conn.execute(
                        f"INSERT INTO media_vault({','.join(use_cols)}) VALUES({placeholders})",
                        tuple(fields[k] for k in use_cols),
                    )

            conn.commit()
        finally:
            conn.close()

        return {
            "case_db_path": case_db,
            "trimmed_messages": trimmed_msgs,
            "trimmed_memory": trimmed_mem,
            "seeded_msg_ids": seeded_msg_ids,
            "next_msg_id": next_mid,
            "origin_ts": origin_ts,
            "origin_media_type": origin_media_type,
        }


def create_shadow_branch(
    prod_db_path: Path,
    *,
    base_data_dir: Optional[Path] = None,
    run_id: Optional[str] = None,
    ttl_hours: float = DEFAULT_BRANCH_TTL_HOURS,
    meta: Optional[dict[str, Any]] = None,
) -> ShadowBranch:
    """Create a brand-new hermetic Shadow Branch cloning live `slavik.db` via SQLite Online Backup."""
    prod_db = Path(prod_db_path).resolve()
    data_dir = Path(base_data_dir).resolve() if base_data_dir else prod_db.parent
    rid = _safe_slug(run_id or f"sb_{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}", max_len=48)
    root = shadow_branches_root(data_dir) / rid
    root.mkdir(parents=True, exist_ok=True)

    artifacts_dir = root / "artifacts"
    media_vault_dir = root / "media_vault"
    sandbox_root = root / "sandbox"
    cases_dir = root / "cases"
    for d in (artifacts_dir, media_vault_dir, sandbox_root, cases_dir, root / "logs"):
        d.mkdir(parents=True, exist_ok=True)

    base_db = root / "base.db"
    if prod_db.exists():
        atomic_sqlite_backup(prod_db, base_db)
    else:
        # Allow unit tests with empty DB path to bootstrap an empty file
        sqlite3.connect(str(base_db)).close()

    now = time.time()
    short_tag = re.sub(r"[^a-z0-9]", "", rid.lower())[-10:] or uuid.uuid4().hex[:8]
    branch = ShadowBranch(
        run_id=rid,
        root_dir=root,
        prod_data_dir=data_dir,
        base_db_path=base_db,
        artifacts_dir=artifacts_dir,
        media_vault_dir=media_vault_dir,
        sandbox_root=sandbox_root,
        cases_dir=cases_dir,
        created_at=now,
        expires_at=now + max(0.05, float(ttl_hours)) * 3600.0,
        container_prefix=f"slavik-shadow-{short_tag}-",
        meta=dict(meta or {}),
    )
    branch.write_meta({"status": "created"})
    return branch


def capture_db_state_snapshot(db_path: Path, chat_id: int) -> dict[str, Any]:
    """Capture lightweight fingerprints of all mutable tables before/after a shadow case."""
    snap: dict[str, Any] = {"tables": {}, "chat_row": {}}
    conn = sqlite3.connect(str(db_path), timeout=10.0)
    conn.row_factory = sqlite3.Row
    try:
        cr = conn.execute("SELECT * FROM chats WHERE chat_id=?", (int(chat_id),)).fetchone()
        if cr:
            snap["chat_row"] = dict(cr)
        for tbl, pk in _DIFF_TABLES:
            try:
                cols = {r[1] for r in conn.execute(f"PRAGMA table_info({tbl})").fetchall()}
                if not cols:
                    continue
                if "scope_chat_id" in cols:
                    rows = conn.execute(f"SELECT * FROM {tbl} WHERE scope_chat_id=? ORDER BY {pk}", (int(chat_id),)).fetchall()
                elif "chat_id" in cols:
                    rows = conn.execute(f"SELECT * FROM {tbl} WHERE chat_id=? ORDER BY {pk}", (int(chat_id),)).fetchall()
                else:
                    rows = conn.execute(f"SELECT * FROM {tbl} ORDER BY {pk}").fetchall()
                snap["tables"][tbl] = {
                    str(r[pk]): {k: r[k] for k in r.keys() if k not in ("embedding", "vec_blob")}
                    for r in rows
                }
            except sqlite3.Error:
                pass
    finally:
        conn.close()
    return snap


def compute_db_state_diff(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    """Compute human- and examiner-readable diff of everything Slavik mutated in the shadow DB."""
    diff: dict[str, Any] = {"chat_settings_changed": {}, "tables": {}, "total_mutations": 0}
    b_chat = before.get("chat_row") or {}
    a_chat = after.get("chat_row") or {}
    for k in sorted(set(b_chat.keys()) | set(a_chat.keys())):
        if b_chat.get(k) != a_chat.get(k):
            diff["chat_settings_changed"][k] = {"before": b_chat.get(k), "after": a_chat.get(k)}
            diff["total_mutations"] += 1

    b_tabs = before.get("tables") or {}
    a_tabs = after.get("tables") or {}
    for tbl in sorted(set(b_tabs.keys()) | set(a_tabs.keys())):
        bt = b_tabs.get(tbl) or {}
        at = a_tabs.get(tbl) or {}
        added = []
        removed = []
        updated = []
        for pk, row in at.items():
            if pk not in bt:
                added.append(_compact_row(row))
            elif bt[pk] != row:
                changed_fields = {k: {"before": bt[pk].get(k), "after": row.get(k)} for k in row if bt[pk].get(k) != row.get(k)}
                if changed_fields:
                    updated.append({"pk": pk, "changes": changed_fields})
        for pk, row in bt.items():
            if pk not in at:
                removed.append(_compact_row(row))
        if added or removed or updated:
            diff["tables"][tbl] = {"added": added[:15], "updated": updated[:15], "removed": removed[:15]}
            diff["total_mutations"] += len(added) + len(removed) + len(updated)
    return diff


def _compact_row(row: dict[str, Any]) -> dict[str, Any]:
    keep = ("id", "doc_id", "family", "subject_id", "slot_key", "statement", "status", "title", "about", "when_local", "user_id", "summary", "target_user", "file_path", "slug")
    out = {}
    for k in keep:
        if k in row and row[k] not in (None, ""):
            v = row[k]
            out[k] = str(v)[:180] if isinstance(v, str) else v
    return out or {k: str(v)[:120] for k, v in list(row.items())[:6]}


def _cleanup_shadow_containers_sync(prefix: str) -> int:
    """Force-remove any Docker containers matching this shadow branch's unique prefix."""
    if not prefix or not prefix.startswith("slavik-shadow-"):
        return 0
    try:
        res = subprocess.run(
            ["docker", "ps", "-aq", "--filter", f"name=^{prefix}"],
            capture_output=True,
            text=True,
            timeout=8.0,
            check=False,
        )
        ids = [x.strip() for x in (res.stdout or "").split() if x.strip()]
        if not ids:
            return 0
        subprocess.run(["docker", "rm", "-f", *ids], capture_output=True, timeout=12.0, check=False)
        return len(ids)
    except Exception:
        return 0


def list_shadow_branches(base_data_dir: Path) -> list[dict[str, Any]]:
    """List all active 24h shadow branches on disk with size, status, and remaining TTL."""
    root = shadow_branches_root(base_data_dir)
    now = time.time()
    out: list[dict[str, Any]] = []
    for d in sorted(root.iterdir(), key=lambda p: p.stat().st_mtime if p.exists() else 0, reverse=True):
        if not d.is_dir():
            continue
        meta_p = d / "branch_meta.json"
        meta: dict[str, Any] = {}
        if meta_p.exists():
            try:
                meta = json.loads(meta_p.read_text(encoding="utf-8"))
            except Exception:
                meta = {}
        created = float(meta.get("created_at") or d.stat().st_mtime)
        expires = float(meta.get("expires_at") or (created + DEFAULT_BRANCH_TTL_HOURS * 3600.0))
        rem_sec = max(0.0, expires - now)
        artifacts = sorted(p.name for p in (d / "artifacts").glob("*") if p.is_file()) if (d / "artifacts").is_dir() else []
        out.append({
            "run_id": d.name,
            "created_at": created,
            "expires_at": expires,
            "remaining_sec": int(rem_sec),
            "expired": now >= expires,
            "size_bytes": _dir_size_bytes(d),
            "status": str(meta.get("status") or "unknown"),
            "suite": str(meta.get("suite") or ""),
            "media_mode": str(meta.get("media_mode") or ""),
            "replay_mode": str(meta.get("replay_mode") or ""),
            "eval_run_id": meta.get("eval_run_id"),
            "has_report": (d / "report.json").exists(),
            "artifacts_count": len(artifacts),
            "artifacts": artifacts[:40],
        })
    return out


def delete_shadow_branch(base_data_dir: Path, run_id: str) -> dict[str, Any]:
    """Safely delete a single shadow branch directory (and reap its Docker containers)."""
    safe_id = _safe_slug(run_id, max_len=64)
    root = shadow_branches_root(base_data_dir).resolve()
    target = (root / safe_id).resolve()
    if target == root or root not in target.parents or not target.exists():
        return {"ok": False, "deleted": False, "error": "Shadow branch not found"}

    prefix = ""
    meta_p = target / "branch_meta.json"
    if meta_p.exists():
        try:
            prefix = str(json.loads(meta_p.read_text(encoding="utf-8")).get("container_prefix") or "")
        except Exception:
            prefix = ""
    containers_removed = _cleanup_shadow_containers_sync(prefix)
    freed = _dir_size_bytes(target)
    shutil.rmtree(target, ignore_errors=True)
    return {"ok": True, "deleted": True, "run_id": safe_id, "freed_bytes": freed, "containers_removed": containers_removed}


def gc_expired_shadow_branches(
    base_data_dir: Path,
    *,
    ttl_hours: Optional[float] = None,
    force_all: bool = False,
) -> dict[str, Any]:
    """Automatically purge shadow branches older than their 24h TTL (safe to call from maintenance_loop)."""
    root = shadow_branches_root(base_data_dir)
    now = time.time()
    deleted: list[str] = []
    freed_bytes = 0
    containers_removed = 0
    for d in list(root.iterdir()):
        if not d.is_dir():
            continue
        meta_p = d / "branch_meta.json"
        meta: dict[str, Any] = {}
        if meta_p.exists():
            try:
                meta = json.loads(meta_p.read_text(encoding="utf-8"))
            except Exception:
                meta = {}
        created = float(meta.get("created_at") or d.stat().st_mtime)
        if ttl_hours is not None:
            expires = created + float(ttl_hours) * 3600.0
        else:
            expires = float(meta.get("expires_at") or (created + DEFAULT_BRANCH_TTL_HOURS * 3600.0))
        # Never delete an actively running branch unless force_all or >4h stale
        if not force_all and str(meta.get("status") or "") == "running" and (now - created) < 4 * 3600.0:
            continue
        if force_all or now >= expires:
            res = delete_shadow_branch(base_data_dir, d.name)
            if res.get("deleted"):
                deleted.append(d.name)
                freed_bytes += int(res.get("freed_bytes") or 0)
                containers_removed += int(res.get("containers_removed") or 0)
    if deleted:
        log.info("Shadow GC purged %d expired branch(es), freed %.2f MB", len(deleted), freed_bytes / 1048576.0)
    return {
        "deleted_count": len(deleted),
        "deleted": deleted,
        "freed_bytes": freed_bytes,
        "containers_removed": containers_removed,
    }
