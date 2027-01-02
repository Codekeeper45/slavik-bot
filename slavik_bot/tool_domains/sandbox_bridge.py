from __future__ import annotations

from ..sandbox_repl import scope_for
from ..project_store import attach_project_messages, attach_project_sources
from ..project_artifacts import ProjectTarget, registry_for, staged, target_for
from ..art_pipeline import ArtRenderService

import asyncio
import math
import shutil
from typing import Sequence
import tempfile
import urllib.parse

from ._shared import *  # noqa: F401,F403
from ._shared import _SAFE_FNAME_RE
from telethon.tl.types import DocumentAttributeAudio, DocumentAttributeVideo
from ..forum_delivery import send_in_topic
from ..media_gate import sniff_media_kind
from ..netguard import assert_public_url
from ..stream_moments import MAX_DURATION_SEC, NON_OWNER_MAX_DURATION_SEC
from ..video_studio import (
    AUDIO_EXTS,
    VIDEO_EXTS,
    download_audio_track,
    download_external_media,
    find_youtube_timecode_windows,
    preflight_verify_media,
    prepare_telegram_video,
    search_music_tracks,
)


def _parse_stage_source(raw: Any) -> dict[str, Any]:
    if type(raw) is int:
        if raw <= 0:
            raise ValueError("invalid_msg_id")
        return {"kind": "message", "msg_id": raw}
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            raise ValueError("invalid_stage_source")
        if s.isdigit() or (s.startswith("#") and s[1:].isdigit()):
            mid = int(s.lstrip("#"))
            if mid <= 0:
                raise ValueError("invalid_msg_id")
            return {"kind": "message", "msg_id": mid}
        if s.lower().startswith("vault:"):
            tail = s.split(":", 1)[1].strip()
            if not tail.isdigit() or int(tail) <= 0:
                raise ValueError("invalid_media_id")
            return {"kind": "vault", "media_id": int(tail)}
        if re.fullmatch(r"A-[0-9a-fA-F]{32}", s):
            return {"kind": "artifact", "artifact_id": s}
        if s.startswith(("avatar:", "A-")):
            return {"kind": "avatar", "ref": s}
        raise ValueError("invalid_stage_source")
    if isinstance(raw, dict):
        kind = str(raw.get("kind") or "").strip().lower()
        if kind not in ("message", "vault", "avatar", "artifact"):
            raise ValueError("invalid_stage_source")
        return dict(raw, kind=kind)
    raise ValueError("invalid_stage_source")


def _stage_bytes_fd_safe(ws_root: Path, rel_filename: str, raw: bytes) -> tuple[str, str]:
    clean = str(rel_filename or "").strip().removeprefix("/workspace/")
    if not clean or clean.startswith("/") or "\x00" in clean or "\\" in clean:
        raise ValueError("invalid_stage_filename")
    raw_parts = [p for p in clean.split("/") if p]
    if not raw_parts or len(raw_parts) > 4 or any(p in (".", "..") for p in raw_parts):
        raise ValueError("invalid_stage_filename")
    parts = [_safe_fname(p, "") for p in raw_parts]
    if any(not p for p in parts):
        raise ValueError("invalid_stage_filename")

    if ws_root.exists() or ws_root.is_symlink():
        st_root = os.lstat(ws_root)
        if not stat.S_ISDIR(st_root.st_mode):
            raise ValueError("symlink_workspace_root")
    else:
        ws_root.mkdir(parents=True, exist_ok=True)
        try:
            ws_root.chmod(0o777)
        except OSError:
            pass

    root_real = ws_root.resolve(strict=True)
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(ws_root, dir_flags)
    try:
        for seg in parts[:-1]:
            try:
                st_seg = os.stat(seg, dir_fd=fd, follow_symlinks=False)
                if not stat.S_ISDIR(st_seg.st_mode):
                    raise ValueError("symlink_or_file_in_stage_path")
            except FileNotFoundError:
                os.mkdir(seg, 0o777, dir_fd=fd)
            child = os.open(seg, dir_flags, dir_fd=fd)
            os.close(fd)
            fd = child

        leaf = parts[-1]
        try:
            st_leaf = os.stat(leaf, dir_fd=fd, follow_symlinks=False)
            if not stat.S_ISREG(st_leaf.st_mode):
                raise ValueError("symlink_or_dir_target_refused")
        except FileNotFoundError:
            pass

        tmp_leaf = f".tmp_stg_{uuid.uuid4().hex[:12]}"
        w_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        wfd = os.open(tmp_leaf, w_flags, 0o644, dir_fd=fd)
        try:
            proc_fd = Path(f"/proc/self/fd/{wfd}")
            if proc_fd.exists():
                real_target = proc_fd.resolve()
                if real_target != root_real and root_real not in real_target.parents:
                    raise ValueError("stage_target_escapes_workspace")
            view = memoryview(raw)
            while view:
                written = os.write(wfd, view)
                view = view[written:]
        except BaseException:
            os.close(wfd)
            try:
                os.unlink(tmp_leaf, dir_fd=fd)
            except OSError:
                pass
            raise
        os.close(wfd)
        try:
            os.replace(tmp_leaf, leaf, src_dir_fd=fd, dst_dir_fd=fd)
        except BaseException:
            try:
                os.unlink(tmp_leaf, dir_fd=fd)
            except OSError:
                pass
            raise
    finally:
        os.close(fd)

    rel_norm = "/".join(parts)
    return f"/workspace/{rel_norm}", rel_norm


def _sniff_staged_mime(raw: bytes, filename: str, mime_hint: str = "") -> str:
    _, sniffed = sniff_media_kind(raw, mime_hint=mime_hint)
    if sniffed and sniffed != "application/octet-stream":
        if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WAVE":
            return "audio/wav"
        return sniffed
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WAVE":
        return "audio/wav"
    if raw[:4] == b"OggS":
        return "audio/ogg"
    if raw[:4] == b"fLaC":
        return "audio/flac"
    if raw[:3] == b"ID3":
        return "audio/mpeg"
    guessed = mimetypes.guess_type(filename)[0]
    if mime_hint and mime_hint != "application/octet-stream":
        return mime_hint
    return guessed or "application/octet-stream"


def _probe_staged_fd_safe(ws_root: Path, rel_path: str, raw: bytes, mime: str) -> dict[str, Any]:
    probe: dict[str, Any] = {
        "duration_sec": 0.0,
        "sample_rate": 0,
        "channels": 0,
        "width": 0,
        "height": 0,
    }
    if mime.startswith("image/") and mime != "image/gif":
        try:
            from PIL import Image
            with Image.open(io.BytesIO(raw)) as im:
                probe["width"], probe["height"] = int(im.width), int(im.height)
        except Exception:
            pass
        return probe

    if not (mime.startswith(("audio/", "video/")) or mime == "image/gif"):
        return probe

    parts = [p for p in rel_path.split("/") if p]
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(ws_root, dir_flags)
    rfd = -1
    try:
        for seg in parts[:-1]:
            child = os.open(seg, dir_flags, dir_fd=fd)
            os.close(fd)
            fd = child
        rfd = os.open(parts[-1], os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0), dir_fd=fd)
        st = os.fstat(rfd)
        if not stat.S_ISREG(st.st_mode):
            return probe
        import shutil as _shutil
        import subprocess as _sp

        fp_bin = _shutil.which("ffprobe") or "/usr/bin/ffprobe"
        with os.fdopen(os.dup(rfd), "rb") as stream:
            res = _sp.run(
                [
                    fp_bin, "-v", "error", "-protocol_whitelist", "pipe,fd",
                    "-show_entries", "format=duration:stream=codec_type,width,height,duration,sample_rate,channels",
                    "-of", "json", "fd:",
                ],
                stdin=stream,
                stdout=_sp.PIPE,
                stderr=_sp.DEVNULL,
                timeout=12,
            )
        if res.returncode == 0 and res.stdout:
            data = json.loads(res.stdout.decode("utf-8", errors="replace") or "{}")
            streams = data.get("streams") or []
            v_st = next((s for s in streams if s.get("codec_type") == "video"), None)
            a_st = next((s for s in streams if s.get("codec_type") == "audio"), None)
            fmt = data.get("format") or {}
            dur_raw = fmt.get("duration") or (v_st or {}).get("duration") or (a_st or {}).get("duration") or 0.0
            try:
                probe["duration_sec"] = round(float(dur_raw or 0.0), 3)
            except (TypeError, ValueError):
                probe["duration_sec"] = 0.0
            if v_st:
                probe["width"] = int(v_st.get("width") or 0)
                probe["height"] = int(v_st.get("height") or 0)
            if a_st:
                try:
                    probe["sample_rate"] = int(a_st.get("sample_rate") or 0)
                except (TypeError, ValueError):
                    probe["sample_rate"] = 0
                try:
                    probe["channels"] = int(a_st.get("channels") or 0)
                except (TypeError, ValueError):
                    probe["channels"] = 0
    except Exception:
        pass
    finally:
        if rfd >= 0:
            try:
                os.close(rfd)
            except OSError:
                pass
        os.close(fd)
    return probe


def validate_preview_actions(actions: Optional[Sequence[dict[str, Any]]]) -> list[dict[str, Any]]:
    """Validate untrusted RPC data before reserving a browser or staging any files."""
    if actions is None:
        return []
    if not isinstance(actions, (list, tuple)) or len(actions) > 15:
        raise ValueError("actions must be an array of at most 15 items")
    result = []
    for i, item in enumerate(actions):
        error = ValueError(f"invalid preview action at index {i}")
        if not isinstance(item, dict):
            raise error
        kind = item.get("type")
        keys = item.keys() - {"type"}
        selector = item.get("selector")
        if "selector" in keys and (not isinstance(selector, str) or not selector.strip()):
            raise error
        if kind == "click":
            if keys != {"selector"} and not (keys == {"x", "y"} and all(
                    type(item[k]) in (int, float) and math.isfinite(item[k]) for k in keys)):
                raise error
        elif kind in ("fill", "select"):
            if keys != {"selector", "value"} or not isinstance(item["value"], str):
                raise error
            if kind == "fill" and len(item["value"]) > 2000:
                raise error
        elif kind == "press":
            if keys not in ({"key"}, {"key", "selector"}) or not isinstance(item["key"], str) or not item["key"]:
                raise error
        elif kind == "hover":
            if keys != {"selector"}:
                raise error
        elif kind == "scroll":
            if keys != {"selector"}:
                if keys - {"x", "y"} or any(type(item[k]) is not int for k in keys):
                    raise error
                item = {"x": 0, "y": 400, **item}
        elif kind == "wait_ms":
            if keys != {"ms"} or type(item["ms"]) is not int:
                raise error
            item = dict(item, ms=max(50, min(3000, item["ms"])))
        else:
            raise error
        result.append(dict(item))
    return result


def _tts_filename(raw, workspace_only, project):
    base = Path(str(raw or "")).name
    is_dot = base.startswith(".")
    if is_dot:
        prefix, body = ".", base[1:]
    elif project and workspace_only and not base.startswith("tmp_"):
        # Project scans include ordinary workspace files.
        prefix, body = "tmp_", base
    else:
        prefix, body = "", base
    sanitized = _SAFE_FNAME_RE.sub("_", body).lstrip(".")
    if not sanitized:
        return f"{prefix}vo_{uuid.uuid4().hex[:12]}.ogg"
    suffix = Path(sanitized).suffix
    if not suffix or len(suffix) > 10:
        stem, suffix = sanitized, ".ogg"
    else:
        stem = sanitized[:-len(suffix)] or f"vo_{uuid.uuid4().hex[:12]}"
    max_stem = max(8, 80 - len(prefix) - len(suffix))
    if len(stem) > max_stem:
        tag = hashlib.sha1(sanitized.encode("utf-8")).hexdigest()[:6]
        stem = f"{stem[:max(1, max_stem - 7)]}_{tag}"
    return f"{prefix}{stem}{suffix}"


def _voice_result(message, receipt):
    data = {}
    if isinstance(message, dict):
        data = message
        message = json.dumps(message, ensure_ascii=False)
    elif isinstance(message, str) and message.lstrip().startswith("{"):
        try:
            data = json.loads(message)
        except ValueError:
            pass
    text = str(message or "")
    data.update(receipt)
    if data.get("ok") is False:
        status = "failed"
    elif data.get("status") in ("queued", "staged", "delivered"):
        status = data["status"]
    elif data.get("artifact_id") and data.get("path"):
        status = "staged"
    elif text.startswith(("Голосовое доставлено в чат", "Голосовое отправлено")):
        status = "delivered"
    elif text.startswith("Длинное/многоголосое голосовое запущено в фоне"):
        status = "queued"
    else:
        status = "failed"
    return dict(data, ok=status != "failed", status=status, message=text, result=text)


class SandboxBridgeMixin:
    async def _art_inputs(self, args):
        """Snapshot only caller-visible inputs. Keep mixed file/portrait lists in caller order."""
        from ..avatar_catalog import art_avatar
        inputs = []
        for value in args.get("refs") or []:
            ref = str(value)
            if ref.startswith(("A-", "avatar:")):
                inputs.append(await art_avatar(self, ref))
            elif ref.isdecimal() or ref.startswith("vault:"):
                mid = int(ref.removeprefix("vault:"))
                item = await self._get_visible_media(mid)
                if not item or not Path(item["file_path"]).is_file():
                    raise ValueError(f"unavailable: vault:{mid}")
                data = await asyncio.to_thread(Path(item["file_path"]).read_bytes)
                inputs.append(dict(kind="vault", media_id=mid, name=f"vault:{mid}", data=data,
                                   chat_id=item.get("chat_id") or self.ctx.chat_id,
                                   source_msg_id=item.get("source_msg_id")))
            elif ref.startswith("img#"):
                store = getattr(self.ctx, "observation_store", None)
                if store is None:
                    raise ValueError(f"unavailable: {ref}")
                inputs.append(dict(kind="file", name=ref, data=store.read(ref)))
            else:
                path, data = await asyncio.to_thread(self._read_ws_file, ref.removeprefix("ws:"))
                inputs.append(dict(kind="file", name=path.name, data=data))
        mids = [int(x) for x in args.get("ref_msg_ids") or []]
        vids = [int(x) for x in args.get("ref_media_ids") or []]
        urls = [str(u).strip() for u in args.get("ref_urls") or []]
        if any(i <= 0 for i in mids + vids) or any(not u.startswith(("http://", "https://")) for u in urls):
            raise ValueError("invalid reference")
        mask = args.get("mask_path")
        mask_bytes = self._read_ws_file(str(mask).removeprefix("ws:"))[1] if mask else None
        names = list(args.get("participant_names") or [])
        if "replied" in names:
            uid, _, _ = await self._resolve_user("replied")
            names = [str(uid) if pn == "replied" else pn for pn in names]
        allowed = []
        if getattr(self.ctx, "is_dm", False):
            from ..dm_bridge import resolve_dm_allowed_chat_map
            allowed = list(await resolve_dm_allowed_chat_map(self.ctx))
        return dict(inputs=inputs, allowed_ref_chat_ids=allowed, participant_names=names, include_sender_avatar=bool(args.get("include_sender_avatar")),
                    ref_msg_ids=mids, ref_media_ids=vids, ref_urls=urls, ref_notes=str(args.get("ref_notes") or ""),
                    edit_mode=bool(args.get("edit_mode")), use_prompt_master=bool(args.get("use_prompt_master", True)),
                    aspect_ratio=str(args.get("aspect_ratio") or ""), size=str(args.get("size") or ""),
                    edit_box=args.get("edit_box"), mask_bytes=mask_bytes,
                    pack=args.get("pack") or "auto", review=args.get("review") or "auto")

    def _write_ref(self, filename, raw):
        c = self.ctx
        dest = c.sandbox.resolve_workspace_path(scope_for(c), filename, is_owner=c.is_owner, for_write=True)
        safe_write_workspace(dest, raw, root=self._ws_root())
        return f"/workspace/{dest.name}"

    async def _do_stage_media(self, args: dict[str, Any]) -> dict[str, Any]:
        c = self.ctx
        if getattr(c, "sandbox", None) is None:
            raise RuntimeError("sandbox_unavailable")
        fence = getattr(c.db, "_work_fence", 0)
        if not c.chat.get("allow_sandbox", 1) or c.chat.get("sandbox_owner_only") and not c.is_owner:
            raise PermissionError("sandbox_unavailable")
        spec = _parse_stage_source(args.get("source"))
        self._consume_rpc_budget("local_media", non_owner_max=24, owner_max=40)
        kind = spec["kind"]
        raw = b""
        ext = "bin"
        mime_hint = ""
        default_name = ""
        source_meta: dict[str, Any] = {"kind": kind}

        if kind == "message":
            if "chat_id" in spec and int(spec["chat_id"] or 0) != int(c.chat_id):
                raise PermissionError("cross_chat_forbidden")
            mid = int(spec.get("msg_id") or spec.get("message_id") or 0)
            if mid <= 0:
                raise ValueError("invalid_msg_id")
            content_rev: Optional[int] = None
            sender_uid = 0
            if getattr(c, "db", None) is not None:
                reader = getattr(c.db, "ro_conn", None) or getattr(c.db, "conn", None)
                if reader is not None:
                    rows = await reader.execute_fetchall(
                        """SELECT speaker_user_id, content_rev, availability FROM memory_source_state
                           WHERE chat_id=? AND msg_id=?
                           UNION ALL
                           SELECT sender_id, content_rev, 'available' FROM messages
                           WHERE chat_id=? AND msg_id=? LIMIT 1""",
                        (int(c.chat_id), mid, int(c.chat_id), mid),
                    )
                    if rows:
                        if rows[0][2] == "erased":
                            raise PermissionError("source_erased")
                        sender_uid = int(rows[0][0] or 0)
                        if rows[0][1] is not None:
                            content_rev = int(rows[0][1])
                elif hasattr(c.db, "get_message_by_id"):
                    db_row = await c.db.get_message_by_id(c.chat_id, mid)
                    if db_row:
                        sender_uid = int(db_row.get("sender_id") or 0)
                        if db_row.get("content_rev") is not None:
                            content_rev = int(db_row["content_rev"])
            if c.client is None:
                raise RuntimeError("telegram_client_unavailable")
            msg = await c.client.get_messages(c.chat_id, ids=mid)
            if not msg or not getattr(msg, "media", None):
                raise ValueError(f"В сообщении #{mid} нет медиа")
            if not sender_uid and getattr(msg, "sender_id", None):
                sender_uid = int(msg.sender_id)
            _, ext_m, mime_hint = await self._detect_media_meta(msg)
            ext = _safe_fname(ext_m, "bin")[:8].lstrip(".") or "bin"
            raw = await self._download_msg_media(msg, max_bytes=55_000_000)
            if content_rev is not None or sender_uid:
                await attach_project_messages(
                    c, [{"msg_id": mid, "sender_id": sender_uid, "content_rev": content_rev or 1}]
                )
            c.verified_msg_ids.add(mid)
            record_call_effect("read_refs", [f"msg:{mid}"])
            source_meta = {"kind": "message", "chat_id": int(c.chat_id), "msg_id": mid}
            if content_rev is not None:
                source_meta["content_rev"] = content_rev
            if sender_uid:
                source_meta["subject_id"] = sender_uid
            default_name = f"msg_{mid}.{ext}"

        elif kind == "vault":
            vid = int(spec.get("media_id") or 0)
            if vid <= 0:
                raise ValueError("invalid_media_id")
            item = await self._get_visible_media(vid)
            if not item:
                raise PermissionError(f"Медиа vault:{vid} недоступно в этом чате")
            fp_raw = str(item.get("file_path") or "").strip()
            if not fp_raw:
                raise ValueError(f"Медиа vault:{vid} не найдено на диске")
            src_fp = Path(fp_raw)
            if src_fp.is_symlink() or not src_fp.is_file():
                raise PermissionError(f"Медиа vault:{vid} недоступно")
            raw = await asyncio.to_thread(safe_read_workspace, src_fp, 55_000_000)
            ext = _safe_fname(src_fp.suffix.lstrip("."), "bin")[:8] or "bin"
            mime_hint = str(item.get("mime_type") or "")
            item_cid = int(item.get("chat_id") or c.chat_id)
            added_by = int(item.get("added_by") or 0)
            src_mid = int(item.get("source_msg_id") or 0)
            if getattr(c, "project_runtime", None) is not None and (added_by or src_mid):
                await attach_project_sources(
                    c.project_runtime,
                    subjects=([added_by] if added_by else ()),
                    origins=([(item_cid, src_mid, 0)] if src_mid else ()),
                )
            c.discovered_vault_ids.add(vid)
            record_call_effect("read_refs", [f"vault:{vid}"])
            source_meta = {"kind": "vault", "media_id": vid, "chat_id": item_cid, "subject_id": added_by}
            if src_mid:
                source_meta["source_msg_id"] = src_mid
            default_name = f"vault_{vid}.{ext}"

        elif kind == "artifact":
            art_id = str(spec.get("artifact_id") or spec.get("ref") or "").strip()
            if not art_id:
                raise ValueError("invalid_artifact_id")
            src_fp: Optional[Path] = None
            mime_hint = ""
            reg = None
            if getattr(c, "project_runtime", None) is not None:
                reg = getattr(c.project_runtime, "registry", None)
            if reg is not None:
                for ref in getattr(reg, "refs", ()) or ():
                    if str(ref.get("artifact_id") or "") == art_id:
                        cpath = str(ref.get("container_path") or "")
                        rel = str(ref.get("rel_path") or "")
                        mime_hint = str(ref.get("mime") or "")
                        if cpath.startswith("/artifacts/") and hasattr(reg, "target"):
                            cand = reg.target.artifacts / rel
                        elif hasattr(reg, "target"):
                            cand = reg.target.workspace / rel
                        else:
                            cand = None
                        if cand is not None and cand.is_file():
                            src_fp = cand
                            break
            if src_fp is None:
                raise FileNotFoundError(
                    f"Артефакт проекта {art_id} не найден в реестре текущей сессии (проверь api.list_project_artifacts())."
                )
            raw = await asyncio.to_thread(safe_read_workspace, src_fp, 55_000_000)
            ext = _safe_fname(src_fp.suffix.lstrip("."), "bin")[:8] or "bin"
            source_meta = {"kind": "artifact", "artifact_id": art_id, "orig_name": src_fp.name}
            default_name = _safe_fname(src_fp.name, f"{art_id[:12]}.{ext}")

        elif kind == "avatar":
            from ..avatar_catalog import catalog_for

            catalog = catalog_for(self)
            ref_s = str(spec.get("ref") or "").strip()
            user_val = spec.get("user") if spec.get("user") is not None else (spec.get("user_ref") or "sender")
            user_s = str(user_val).strip() or "sender"
            idx = int(spec.get("index") or 0)
            if ref_s:
                addr = ref_s
            elif user_s.startswith(("avatar:", "A-")):
                addr = user_s
            else:
                addr = f"avatar:{user_s}/{idx}"
            uid, photo_id, raw, mime_hint, meta = await catalog.resolve(addr)
            ext = "png" if "png" in (mime_hint or "") else ("webp" if "webp" in (mime_hint or "") else "jpg")
            eff_ref = str(meta.get("ref") or ref_s or addr)
            record_call_effect("read_refs", [eff_ref])
            source_meta = {
                "kind": "avatar",
                "subject_id": int(uid),
                "photo_id": photo_id,
                "index": int(meta.get("index", idx)),
                "ref": eff_ref,
            }
            default_name = f"avatar_{uid}_{photo_id or 'all'}.{ext}"

        if not raw:
            raise ValueError("empty_media")
        req_name = str(args.get("filename") or spec.get("filename") or "").strip()
        target_rel = req_name or default_name
        if not Path(target_rel).suffix:
            target_rel = f"{target_rel}.{ext}"

        location = getattr(c.sandbox, "workspace_location", None)
        ws_root = location(scope_for(c), is_owner=c.is_owner) if location else self._ws_root()
        writing = asyncio.create_task(asyncio.to_thread(_stage_bytes_fd_safe, ws_root, target_rel, raw))
        digest = hashlib.sha256(raw).hexdigest()
        from ..work_sources import register, remove_files
        source = (source_meta.get("chat_id", c.chat_id),
                  source_meta.get("msg_id", source_meta.get("source_msg_id", 0)),
                  source_meta.get("content_rev", 0), source_meta.get("subject_id", 0))
        try:
            ws_path, rel_norm = await asyncio.shield(writing)
            eff_mime = _sniff_staged_mime(raw, rel_norm, mime_hint=mime_hint)
            probe = await asyncio.to_thread(_probe_staged_fd_safe, ws_root, rel_norm, raw, eff_mime)
            aid = await register(c, ws_root, ws_path, digest, len(raw), role="source", sources=[source], fence=fence)
        except BaseException:
            await asyncio.gather(writing, return_exceptions=True)
            if not writing.cancelled() and not writing.exception():
                await asyncio.to_thread(remove_files, [(ws_root, writing.result()[0], digest)])
            raise
        c.work_origins.add(source)
        return {
            "artifact_id": aid,
            "ok": True,
            "path": ws_path,
            "mime": eff_mime,
            "bytes": len(raw),
            "sha256": digest,
            "source": source_meta,
            "probe": probe,
        }


    async def _sandbox_rpc(self, method: str, args: dict[str, Any], *,
                           browser_file: tuple[Path, bytes] | None = None) -> Any:
        """Capability bridge. Every call is scoped to THIS chat_id / workspace and goes through the same
        permission flags and quotas as the direct tools (no bypass via python_repl)."""
        c = self.ctx
        args = args if isinstance(args, dict) else {}
        from ..capabilities import requires_turn_update_check

        if requires_turn_update_check(method, args) and getattr(c, "updates", None):
            update = await c.updates.poll(c)
            if update:
                raise RuntimeError("Отправка отложена. Уточнение автора — " + update)
        from ..multimodal_turn import observe
        from ..work_state import BATCH_METHODS
        if method in BATCH_METHODS:
            from ..batch_manifest import batch_rpc
            location = getattr(c.sandbox, "workspace_location", None)
            root = location(scope_for(c), is_owner=c.is_owner) if location else self._ws_root()
            target = getattr(c, "output_target", None)
            artifacts = target.artifacts_dir if isinstance(target, ProjectTarget) else None
            return await batch_rpc(c, method, args, root, artifacts)
        if method == "stage_media":
            return await self._do_stage_media(args)
        if method in ("look", "observe"):
            path = str(args.get("path") or "")
            from ..avatar_catalog import catalog_for
            if path.startswith(("avatar:", "A-")):
                _, _, raw, _, _ = await catalog_for(self).resolve(path)
                source = path
            else:
                _, raw = await asyncio.to_thread(self._read_ws_file, path.removeprefix("ws:"))
                source = "ws:" + path.removeprefix("ws:")
            return await observe(c, raw, source, crop=args.get("crop"),
                                 label=str(args.get("label") or ""), pin=bool(args.get("pin")))
        project_output = isinstance(getattr(c, "output_target", None), ProjectTarget)
        if project_output and method in ("send_photo", "send_video", "send_file", "send_album", "send_sticker_file"):
            if method == "send_sticker_file" and not c.chat.get("allow_stickers", 1):
                raise PermissionError("Стикеры отключены")
            if args.get("voice_note") and not c.chat.get("allow_voice", 1):
                raise PermissionError("Голосовые отключены")
            paths = args.get("paths") if method == "send_album" else [args.get("path")]
            if not isinstance(paths, list) or (method == "send_album" and not 2 <= len(paths) <= 10):
                raise ValueError("Expected 2–10 album paths")
            registry = registry_for(c)
            producer = "video" if method == "send_video" or getattr(c, "_in_video_director", False) else "python_repl"
            results = [staged(await registry.run(registry.register_file, str(path or ""), producer=producer))
                       for path in paths]
            if producer == "video":
                c.staged_videos.extend(r for r in results if r["kind"] == "video")
            return results[0] if len(results) == 1 else dict(results[0], artifacts=results)
        if method == "web_search":
            self._consume_rpc_budget("web", non_owner_max=12, owner_max=24)
            return await self._do_web_search(
                str(args.get("query") or ""),
                topic=str(args.get("topic") or "general"),
                time_range=str(args.get("time_range") or ""),
                max_results=int(args.get("max_results") or 5),
                search_depth=str(args.get("search_depth") or "basic"),
                include_images=bool(args.get("include_images", False)),
                include_domains=args.get("include_domains"),
                exclude_domains=args.get("exclude_domains"),
                include_raw_content=bool(args.get("include_raw_content", False)),
                platform=str(args.get("platform") or ""),
                mode=str(args.get("mode") or "fast"),
                providers=args.get("providers") if isinstance(args.get("providers"), list) else None,
                read_top=int(args.get("read_top") or 0),
            )
        if method == "web_image_search":
            self._consume_rpc_budget("web", non_owner_max=12, owner_max=24)
            return await self._do_web_image_search(
                str(args.get("query") or ""),
                max_results=int(args.get("max_results") or 6),
                prefer_canon=bool(args.get("prefer_canon", False)),
                source=str(args.get("source") or "all"),
                time_range=str(args.get("time_range") or ""),
                region=str(args.get("region") or ""),
                size=str(args.get("size") or ""),
                image_type=str(args.get("image_type") or ""),
                include_domains=args.get("include_domains"),
                exclude_domains=args.get("exclude_domains"),
                cursor=int(args.get("cursor") or 0),
                image_providers=args.get("image_providers") if isinstance(args.get("image_providers"), list) else None,
            )
        if method == "web_inspect_image":
            return await self._do_web_inspect_image(str(args.get("url") or ""), question=str(args.get("question") or ""),
                                                    view=str(args.get("view") or "describe"))
        if method == "list_project_artifacts":
            reg = getattr(getattr(c, "project_runtime", None), "registry", None)
            refs = list(getattr(reg, "refs", ()) or ()) if reg is not None else []
            out_a = [
                {
                    "artifact_id": str(r.get("artifact_id") or ""),
                    "path": str(r.get("container_path") or ""),
                    "rel_path": str(r.get("rel_path") or ""),
                    "kind": str(r.get("kind") or ""),
                    "mime": str(r.get("mime") or ""),
                    "bytes": int(r.get("bytes") or 0),
                    "delivered": bool(r.get("delivered", False)),
                    "author": str(r.get("author") or ""),
                    "work_url": str(r.get("work_url") or r.get("source_url") or ""),
                }
                for r in refs
            ]
            return {"ok": True, "count": len(out_a), "artifacts": out_a}

        if method == "check_chat_duplicates":
            raw_items = args.get("items") or []
            if isinstance(raw_items, str):
                raw_items = [raw_items]
            if not isinstance(raw_items, list):
                raise ValueError("items должен быть списком путей /workspace или URL")
            from ..media_gate import compute_dhash
            results_dup: list[dict[str, Any]] = []
            seen_local_sha: dict[str, int] = {}
            seen_local_dh: list[tuple[int, int]] = []
            max_ham = max(0, min(12, int(args.get("max_hamming") or 5)))
            for idx_d, it in enumerate(raw_items[:40]):
                s_it = str(it or "").strip()
                if not s_it:
                    continue
                entry: dict[str, Any] = {"item": s_it, "already_in_chat": False, "duplicate_in_batch": False}
                sha_d = ""
                dh_d = ""
                if s_it.startswith(("http://", "https://")):
                    if getattr(c, "db", None) is not None and hasattr(c.db, "check_chat_visual_duplicate"):
                        hit_u = await c.db.check_chat_visual_duplicate(c.chat_id, canonical_url=s_it, work_url=s_it, max_hamming=max_ham)
                        if hit_u:
                            entry["already_in_chat"] = True
                            entry["chat_duplicate"] = hit_u
                else:
                    try:
                        _fp_d, raw_d = self._read_ws_file(s_it, max_bytes=20 * 1024 * 1024)
                        sha_d = hashlib.sha256(raw_d).hexdigest()
                        dh_d = await asyncio.to_thread(compute_dhash, raw_d)
                        entry["sha256"] = sha_d[:16]
                        entry["dhash"] = dh_d
                        if sha_d in seen_local_sha:
                            entry["duplicate_in_batch"] = True
                            entry["batch_dup_of_index"] = seen_local_sha[sha_d]
                        else:
                            seen_local_sha[sha_d] = idx_d
                        if dh_d and len(dh_d) == 16:
                            dh_i = int(dh_d, 16)
                            if not entry["duplicate_in_batch"]:
                                for prev_idx, prev_dh in seen_local_dh:
                                    if (dh_i ^ prev_dh).bit_count() <= max_ham:
                                        entry["duplicate_in_batch"] = True
                                        entry["batch_dup_of_index"] = prev_idx
                                        break
                            seen_local_dh.append((idx_d, dh_i))
                        if getattr(c, "db", None) is not None and hasattr(c.db, "check_chat_visual_duplicate"):
                            hit_d = await c.db.check_chat_visual_duplicate(
                                c.chat_id, sha256=sha_d, dhash=dh_d, max_hamming=max_ham,
                            )
                            if hit_d:
                                entry["already_in_chat"] = True
                                entry["chat_duplicate"] = hit_d
                    except Exception as de:
                        entry["error"] = str(de)[:120]
                results_dup.append(entry)
            fresh = [r["item"] for r in results_dup if not r.get("already_in_chat") and not r.get("duplicate_in_batch") and not r.get("error")]
            return {"ok": True, "checked": len(results_dup), "fresh_count": len(fresh), "fresh_items": fresh, "results": results_dup}

        if method == "send_web_image":
            urls_rpc = args.get("urls")
            if isinstance(urls_rpc, list) and len(urls_rpc) >= 2:
                return await self._do_send_web_album(
                    [str(x) for x in urls_rpc if str(x).strip()][:20],
                    caption=str(args.get("caption") or ""),
                )
            return await self._do_send_web_image(
                str(args.get("url") or (urls_rpc[0] if isinstance(urls_rpc, list) and urls_rpc else "") or ""),
                caption=str(args.get("caption") or ""),
                save_to_vault=bool(args.get("save_to_vault", False)),
                title=str(args.get("title") or ""),
                tags=str(args.get("tags") or ""),
            )
        if method == "save_web_image":
            return await self._do_save_web_image(
                str(args.get("url") or ""),
                title=str(args.get("title") or "Картинка из интернета"),
                tags=str(args.get("tags") or ""),
                note=str(args.get("note") or ""),
            )
        if method == "web_extract":
            self._consume_rpc_budget("web", non_owner_max=12, owner_max=24)
            return await self._do_web_extract(
                args.get("urls") or [],
                extract_depth=str(args.get("extract_depth") or "basic"),
                format=str(args.get("format") or "markdown"),
                include_images=bool(args.get("include_images", False)),
            )
        if method == "web_crawl":
            self._consume_rpc_budget("web", non_owner_max=12, owner_max=24)
            return await self._do_web_crawl(
                str(args.get("url") or ""),
                str(args.get("instructions") or ""),
                max_depth=int(args.get("max_depth") or 2),
                limit=int(args.get("limit") or WEB_CRAWL_MAX_PAGES),
            )
        if method == "web_map":
            self._consume_rpc_budget("web", non_owner_max=12, owner_max=24)
            return await self._do_web_map(
                str(args.get("url") or ""),
                instructions=str(args.get("instructions") or ""),
                max_depth=int(args.get("max_depth") or 2),
                limit=int(args.get("limit") or WEB_MAP_MAX_URLS),
            )
        if method == "tavily_api":
            self._consume_rpc_budget("web", non_owner_max=12, owner_max=24)
            return await self._do_tavily_api(
                str(args.get("endpoint") or ""),
                args.get("payload") if isinstance(args.get("payload"), dict) else {},
            )
        if method == "fetch_url":
            self._consume_rpc_budget("web", non_owner_max=12, owner_max=24)
            return await self._do_fetch_url(str(args.get("url") or ""))

        if method == "chat_topics":
            return await self._do_list_forum_topics(limit=int(args.get("limit") or 40))

        if method == "chat_search":
            req_l = max(1, min(2000, int(args.get("limit") or 100)))
            return await self._do_chat_search(
                query=str(args.get("query") or ""),
                queries=(args.get("queries") if isinstance(args.get("queries"), list) else None),
                before_id=int(args.get("before_id") or 0),
                min_id=int(args.get("min_id") or 0),
                reverse=bool(args.get("reverse", False)),
                deep=bool(args.get("deep", False)) or (req_l > 150),
                max_return=req_l,
                sender=str(args.get("sender") or ""),
                media_filter=str(args.get("media_filter") or "all"),
                limit=req_l,
                date_from=str(args.get("date_from") or ""),
                date_to=str(args.get("date_to") or ""),
                period=str(args.get("period") or ""),
                exact=bool(args.get("exact", False)),
                case_sensitive=bool(args.get("case_sensitive", False)),
                regex=bool(args.get("regex", False)),
                topic_ids=args.get("topic_ids"),
            )
        if method == "count_mentions":
            return await self._do_count_mentions(
                query=str(args.get("query") or ""),
                queries=(args.get("queries") if isinstance(args.get("queries"), list) else None),
                topic_ids=args.get("topic_ids", "all"),
                sender=str(args.get("sender") or ""),
                max_scan=int(args.get("max_scan") or 3000),
            )
        if method == "check_my_quota":
            return await self._do_check_my_quota(target_user=str(args.get("target_user") or "sender"))
        if method == "chat_context":
            return await self._do_chat_read_context(
                int(args.get("msg_id") or 0),
                before=int(args.get("before") or 8),
                after=int(args.get("after") or 8),
            )
        if method == "chat_semantic_search":
            self._consume_rpc_budget("semantic", non_owner_max=6, owner_max=16)
            scan = await self._do_chat_ant_search(
                str(args.get("query") or ""),
                int(args.get("limit") or 2000),
                period=str(args.get("period") or "recent").strip(),
                criteria=(args.get("criteria") if isinstance(args.get("criteria"), list) else None),
                before_id=int(args.get("before_id") or 0),
                date_from=str(args.get("date_from") or ""),
                date_to=str(args.get("date_to") or ""),
                sender=str(args.get("sender") or ""),
                topic_ids=args.get("topic_ids"),
            )

            return scan.display()

        if method == "click_bot_button":
            self._consume_rpc_budget("action", non_owner_max=6, owner_max=15)
            from ..bot_buttons import click_message_button
            return await click_message_button(c, message_id=int(args.get("message_id") or 0), button_text=str(args.get("button_text") or ""), row=int(args.get("row") if args.get("row") is not None else -1), col=int(args.get("col") if args.get("col") is not None else -1))

        if method == "vision":
            self._consume_rpc_budget("vision", non_owner_max=10, owner_max=20)
            return await self._do_inspect_image(args.get("target"), str(args.get("question") or ""),
                                                view=str(args.get("view") or "describe"))

        if method == "render_html_browser":
            self._consume_rpc_budget("vision", non_owner_max=10, owner_max=20)
            return await self._do_render_html_browser(
                path=str(args.get("path") or ""),
                output=str(args.get("output") or ""),
                width=int(args.get("width") or 1280),
                height=int(args.get("height") or 800),
                wait_ms=args.get("wait_ms"),
                actions=args.get("actions"),
                full_page=bool(args.get("full_page", False)),
            )

        if method == "ocr_vlm":
            self._consume_rpc_budget("vision", non_owner_max=10, owner_max=20)
            tgt = args.get("target")
            raw_b, mime_o = b"", "image/jpeg"
            mid_o = 0
            if isinstance(tgt, int):
                mid_o = tgt
            elif isinstance(tgt, str) and tgt.strip().lstrip("#").isdigit():
                mid_o = int(tgt.strip().lstrip("#"))
            if mid_o > 0:
                if c.client is None:
                    return ""
                m_o = await c.client.get_messages(c.chat_id, ids=mid_o)
                if m_o:
                    raw_b, mime_o = await download_best_visual(c.client, m_o, max_bytes=12_000_000)
                    c.verified_msg_ids.add(mid_o)
            elif tgt:
                fp_o, raw_b = self._read_ws_file(str(tgt), max_bytes=12 * 1024 * 1024)
                ext_o = fp_o.suffix.lower()
                mime_o = {".png": "image/png", ".webp": "image/webp", ".gif": "image/gif"}.get(ext_o, "image/jpeg")
            if not raw_b:
                return ""
            from ..llm import resolve_vision_model
            vis_fb = await resolve_vision_model(c.db, c.chat, c.settings)
            return await c.llm.ocr_image(
                raw_b,
                mime_type=mime_o or "image/jpeg",
                hint=str(args.get("hint") or ""),
                allow_nsfw=bool(c.chat.get("allow_nsfw", 0)),
                fallback_model=vis_fb,
            )

        if method == "inspect_pdf":
            self._consume_rpc_budget("vision", non_owner_max=10, owner_max=20)
            tgt_p = args.get("target")
            raw_p, fname_p = b"", "document.pdf"
            mid_p = 0
            if isinstance(tgt_p, int):
                mid_p = tgt_p
            elif isinstance(tgt_p, str) and tgt_p.strip().lstrip("#").isdigit():
                mid_p = int(tgt_p.strip().lstrip("#"))
            if mid_p > 0:
                if c.client is None:
                    return "Telegram-клиент недоступен."
                m_p = await c.client.get_messages(c.chat_id, ids=mid_p)
                if not m_p or not getattr(m_p, "media", None):
                    return f"В сообщении #{mid_p} нет PDF-документа."
                doc_p = getattr(m_p.media, "document", None)
                if doc_p is not None:
                    fsize_p = int(getattr(doc_p, "size", 0) or 0)
                    if fsize_p > 15 * 1024 * 1024:
                        return f"PDF в #{mid_p} слишком большой ({fsize_p / 1_048_576:.1f} МБ > 15 МБ)."
                    for a_p in getattr(doc_p, "attributes", None) or ():
                        if getattr(a_p, "file_name", None):
                            fname_p = str(a_p.file_name)
                            break
                from ..media_cache import download_media_cached
                raw_p = await download_media_cached(c.client, m_p, chat_id=int(c.chat_id), msg_id=mid_p, timeout=30.0)
                c.verified_msg_ids.add(mid_p)
            elif tgt_p:
                fp_p, raw_p = self._read_ws_file(str(tgt_p), max_bytes=15 * 1024 * 1024)
                fname_p = fp_p.name
            if not raw_p:
                return "Не удалось прочитать PDF-файл."
            q_pdf = str(args.get("question") or "").strip()
            from .primitives import parse_attachment_bytes
            loc_txt = await asyncio.to_thread(parse_attachment_bytes, raw_p, fname_p, "application/pdf", 8000)
            loc_body = "\n".join(loc_txt.splitlines()[2:]).strip() if len(loc_txt.splitlines()) > 2 else ""
            if len(loc_body) >= 120 and not q_pdf and "на хосте нет fitz/pypdf" not in loc_txt:
                return loc_txt
            pdf_res = await c.llm.describe_file(
                raw_p, filename=fname_p, mime_type="application/pdf", prompt=q_pdf,
                allow_nsfw=bool(c.chat.get("allow_nsfw", 0)),
            )
            if pdf_res.get("ok") and pdf_res.get("text"):
                return str(pdf_res["text"])
            return loc_txt or str(pdf_res.get("error") or "Не удалось разобрать PDF.")

        if method == "llm":
            self._consume_rpc_budget("llm", non_owner_max=8, owner_max=20)
            # Never honor arbitrary model selection from sandbox code (defense-in-depth cost/privilege control)
            mdl = c.chat.get("aux_model_override") or await c.db.get_setting(
                "aux_model", c.settings.default_aux_model
            )
            try:
                temp = max(0.0, min(1.5, float(args.get("temperature") or 0.4)))
            except (TypeError, ValueError):
                temp = 0.4
            res = await c.llm.chat_complete(
                [{"role": "user", "content": str(args.get("prompt") or "")[:14000]}],
                model=mdl,
                temperature=temp,
                reasoning_effort="none",
                max_tokens=1200,
                session_key=f"sandbox_llm_{c.chat_id}",
            )
            return (res.get("content") or "").strip()

        if method in ("generate_image", "generate_art_to_file"):
            if not c.chat.get("allow_art", 1):
                raise RuntimeError("Генерация картинок выключена в этом чате")
            prompt = str(args.get("prompt") or "").strip()
            if not prompt:
                raise ValueError("Пустой промпт для картинки")
            # Validate cheap things BEFORE consuming the art quota
            from ..quotas import consume_art_when_ready, format_quota_denial_reason
            q = await consume_art_when_ready(
                lambda: c.quotas.check_and_consume(c.chat_id, c.quota_user_id, kind="art", is_dm=c.is_dm))
            if not q.allowed:
                raise RuntimeError(format_quota_denial_reason(q) or "Лимит картинок исчерпан")
            art_report: dict[str, Any] = {}
            try:
                img_bytes, mime = await ArtRenderService(c, target_for(c)).render(
                    report=art_report, client=c.client, chat=c.chat, user_id=c.sender_id, user_name=c.sender_name,
                    raw_request=prompt, topic_id=c.thread_id or 0, **await self._art_inputs(args),
                )
            except BaseException:
                if hasattr(c.quotas, "refund_art"):
                    try:
                        await asyncio.shield(c.quotas.refund_art(c.chat_id, c.quota_user_id, q))
                    except Exception:
                        pass
                raise
            if project_output:
                result = await ArtRenderService(c, c.output_target).save(
                    img_bytes, mime, filename=_safe_fname(args.get("filename"), ""))
                result.update(size_bytes=len(img_bytes), **art_report)
                if args.get("observe") and method == "generate_art_to_file":
                    result["observation"] = await observe(c, img_bytes, "ws:" + result["path"])
                return result if method == "generate_art_to_file" else result["path"]
            ext = "png" if "png" in mime else "jpg"
            fname = _safe_fname(args.get("filename"), f"gen_{uuid.uuid4().hex[:8]}.{ext}")
            dest = c.sandbox.resolve_workspace_path(scope_for(c), fname, is_owner=c.is_owner, for_write=True)
            safe_write_workspace(dest, img_bytes, root=self._ws_root())
            remark = " ".join(filter(None, (art_report.get("missing_refs"), art_report.get("self_check"))))
            if method == "generate_art_to_file":
                out_g = {**art_report, "ok": True, "path": f"/workspace/{dest.name}", "mime": mime, "size_bytes": len(img_bytes)}
                if args.get("observe"):
                    out_g["observation"] = await observe(c, img_bytes, "ws:" + out_g["path"])
                return dict(out_g, self_check=remark) if remark else out_g
            if remark:
                c.repl_notes.append(f"самопроверка /workspace/{dest.name}: {remark}")
            return f"/workspace/{dest.name}"

        if method == "generate_arts_to_files":
            if not c.chat.get("allow_art", 1):
                raise RuntimeError("Генерация картинок выключена в этом чате")
            raw_items = args.get("items")
            if not isinstance(raw_items, list) or not raw_items:
                raise ValueError("items должен быть непустым списком словарей с полем prompt")
            if len(raw_items) > 6:
                raise ValueError("За один вызов generate_arts_to_files можно заказать до 6 изображений")
            width = max(1, min(5, int(args.get("concurrency") or 3)))
            from ..quotas import consume_art_when_ready, format_quota_denial_reason

            prepared: list[dict[str, Any]] = []
            for idx_it, raw_it in enumerate(raw_items):
                if not isinstance(raw_it, dict) or not str(raw_it.get("prompt") or "").strip():
                    prepared.append({"index": idx_it, "error": "Пустой промпт"})
                    continue
                prepared.append(dict(index=idx_it, prompt=str(raw_it["prompt"]).strip(),
                                     filename=str(raw_it.get("filename") or ""), args=raw_it))

            # Deduplicate identical requested filenames inside the same batch so outputs never overwrite each other.
            used_fnames: set[str] = set()
            for entry in prepared:
                if entry.get("error"):
                    continue
                raw_fn = str(entry.get("filename") or "").strip()
                if raw_fn:
                    p_fn = Path(raw_fn)
                    stem, suf = p_fn.stem, p_fn.suffix
                    cand_fn = p_fn.name
                    seq = 2
                    while cand_fn.lower() in used_fnames:
                        cand_fn = f"{stem}_{seq}{suf}"
                        seq += 1
                    used_fnames.add(cand_fn.lower())
                    entry["filename"] = cand_fn

            # Charge quotas upfront sequentially (skip_cooldown for 2nd+ items in the same batch so a 5-page series
            # doesn't stall 150s on per-chat cooldown!). Track uncompleted charges for cancel-safe refunds!
            charged_entries: list[dict[str, Any]] = []
            try:
                for entry in prepared:
                    if entry.get("error"):
                        continue
                    skip_cd = bool(charged_entries)
                    async def _consume(sc=skip_cd):
                        try:
                            return await c.quotas.check_and_consume(
                                c.chat_id, c.quota_user_id, kind="art", is_dm=c.is_dm, skip_cooldown=sc
                            )
                        except TypeError:
                            return await c.quotas.check_and_consume(
                                c.chat_id, c.quota_user_id, kind="art", is_dm=c.is_dm
                            )
                    q_it = await consume_art_when_ready(_consume)
                    if not q_it.allowed:
                        entry["error"] = format_quota_denial_reason(q_it) or "Лимит картинок исчерпан"
                    else:
                        entry["quota"] = q_it
                        entry["_done_or_refunded"] = False
                        charged_entries.append(entry)

                sem = asyncio.Semaphore(width)

                async def _run_item(entry: dict[str, Any]) -> dict[str, Any]:
                    idx_it = entry["index"]
                    if entry.get("error"):
                        return {"index": idx_it, "ok": False, "error": entry["error"], "quota_refunded": False}
                    q_it = entry["quota"]
                    art_report: dict[str, Any] = {}
                    try:
                        async with sem:
                            img_bytes, mime = await ArtRenderService(c, target_for(c)).render(
                                report=art_report,
                                client=c.client,
                                chat=c.chat,
                                user_id=c.sender_id,
                                user_name=c.sender_name,
                                raw_request=entry["prompt"], topic_id=c.thread_id or 0,
                                **await self._art_inputs(entry["args"]),
                            )
                        if project_output:
                            result = await ArtRenderService(c, c.output_target).save(
                                img_bytes, mime, filename=_safe_fname(entry["filename"], ""))
                            entry["_done_or_refunded"] = True
                            if entry["args"].get("observe"):
                                result["observation"] = await observe(c, img_bytes, "ws:" + result["path"])
                            return dict(result, index=idx_it, size_bytes=len(img_bytes), **art_report)
                        ext = "png" if "png" in mime else "jpg"
                        fname = _safe_fname(entry["filename"], f"gen_{idx_it + 1}_{uuid.uuid4().hex[:8]}.{ext}")
                        dest = c.sandbox.resolve_workspace_path(scope_for(c), fname, is_owner=c.is_owner, for_write=True)
                        safe_write_workspace(dest, img_bytes, root=self._ws_root())
                        entry["_done_or_refunded"] = True
                        remark = " ".join(filter(None, (art_report.get("missing_refs"), art_report.get("self_check"))))
                        out_i: dict[str, Any] = {
                            "index": idx_it,
                            "ok": True,
                            "path": f"/workspace/{dest.name}",
                            "mime": mime,
                            "size_bytes": len(img_bytes),
                        }
                        out_i.update(art_report)
                        if entry["args"].get("observe"):
                            out_i["observation"] = await observe(c, img_bytes, "ws:" + out_i["path"])
                        if remark:
                            out_i["self_check"] = remark
                        return out_i
                    except asyncio.CancelledError:
                        if not entry.get("_done_or_refunded") and hasattr(c.quotas, "refund_art"):
                            entry["_done_or_refunded"] = True
                            try:
                                await asyncio.shield(c.quotas.refund_art(c.chat_id, c.quota_user_id, q_it))
                            except Exception:
                                pass
                        raise
                    except Exception as exc:
                        refunded = False
                        if not entry.get("_done_or_refunded") and hasattr(c.quotas, "refund_art"):
                            entry["_done_or_refunded"] = True
                            try:
                                await c.quotas.refund_art(c.chat_id, c.quota_user_id, q_it)
                                refunded = True
                            except Exception:
                                pass
                        return {
                            "index": idx_it,
                            "ok": False,
                            "error": f"{type(exc).__name__}: {str(exc)[:200]}",
                            "quota_refunded": refunded,
                        }

                results = list(await asyncio.gather(*(_run_item(e) for e in prepared)))
            except BaseException:
                # Refund any pre-charged items that were cancelled before completing.
                for entry in charged_entries:
                    if not entry.get("_done_or_refunded") and hasattr(c.quotas, "refund_art"):
                        entry["_done_or_refunded"] = True
                        try:
                            await asyncio.shield(c.quotas.refund_art(c.chat_id, c.quota_user_id, entry["quota"]))
                        except Exception:
                            pass
                raise
            succeeded = sum(1 for r in results if r.get("ok"))
            return {
                "ok": succeeded > 0,
                "succeeded": succeeded,
                "failed": len(results) - succeeded,
                "results": results,
            }

        if method == "tts_to_files":
            items = args.get("items")
            if not isinstance(items, list) or not items:
                raise ValueError("invalid_tts_items")
            limit = max(1, min(4, int(args.get("concurrency", 3))))
            sem = asyncio.Semaphore(limit)
            reserved = set()

            async def render_item(index, item):
                if not isinstance(item, dict):
                    return dict(ok=False, index=index, error="invalid_tts_item")
                workspace = bool(args.get("workspace_only") or item.get("workspace_only"))
                name = _tts_filename(item.get("filename"), workspace, project_output)
                if name in reserved:
                    return dict(ok=False, index=index, error="duplicate_filename", filename=name)
                reserved.add(name)
                async with sem:
                    try:
                        row = await self._sandbox_rpc(
                            "tts_to_file",
                            dict(item, filename=name, workspace_only=workspace, _canonical_filename=True),
                        )
                    except Exception as exc:
                        row = dict(ok=False, error=public_error(exc), error_type=type(exc).__name__)
                    return dict(row, index=index)

            results = await asyncio.gather(*(render_item(i, item) for i, item in enumerate(items)))
            succeeded = sum(bool(r.get("ok")) for r in results)
            return dict(ok=succeeded == len(items), succeeded=succeeded, failed=len(items) - succeeded,
                        concurrency=limit, results=results)

        if method == "tts_to_file":
            if not c.chat.get("allow_voice", 1):
                raise RuntimeError("Озвучка отключена в этом чате")
            txt = str(args.get("text") or "").strip()
            if not txt:
                raise ValueError("Пустой текст для tts_to_file")
            self._consume_rpc_budget("tts", non_owner_max=24, owner_max=96)
            from ..fish_voice import DEFAULT_FISH_VOICE_ID, is_unvoiced_toster_character, lookup_fish_voice
            from ..gemini_tts import is_gemini_voice, resolve_gemini_voice
            from ..video_meme import probe_video_info

            explicit_v = str(args.get("voice_id") or "").strip()
            if is_unvoiced_toster_character(explicit_v):
                return dict(ok=False, no_verified_voice=True, error="no_verified_voice", requested_voice=explicit_v)
            chat_v = str(c.chat.get("voice_override") or "").split("|", 1)[0].strip()
            p_voice = str((c.persona or {}).get("voice_id") or "").strip()
            global_prov = (await c.db.get_setting("tts_provider", c.settings.default_tts_provider) or "fish").strip().lower()
            global_voice = (await c.db.get_setting("tts_voice", c.settings.default_tts_voice) or DEFAULT_FISH_VOICE_ID).strip()
            raw_v = explicit_v or chat_v or p_voice or global_voice
            fish_ok = bool(getattr(c.fish, "available", False))
            gemini_ok = bool(getattr(getattr(c.llm, "gemini_tts", None), "available", False))
            if raw_v.startswith(("ru-", "kk-", "uk-", "en-")):
                prov, voice = "edge", raw_v
            elif is_gemini_voice(raw_v) and gemini_ok:
                prov, voice = "gemini", resolve_gemini_voice(raw_v)["name"]
            elif explicit_v or fish_ok and global_prov == "fish":
                prov = "fish"
                voice = await lookup_fish_voice(raw_v, c.fish)
                if explicit_v and not voice:
                    return dict(ok=False, error="voice_not_found", requested_voice=explicit_v, catalog_hits=0)
                voice = voice or DEFAULT_FISH_VOICE_ID
            elif gemini_ok:
                prov, voice = "gemini", resolve_gemini_voice(raw_v)["name"]
            else:
                prov, voice = global_prov or "edge", raw_v
            from ..tools import VoiceRenderService
            service = VoiceRenderService(c, target_for(c))
            try:
                ogg, tts_meta = await service.render(
                    txt,
                    provider=prov,
                    voice=voice,
                    style=str(args.get("style") or ""),
                    scene=str(args.get("scene") or ""),
                    pace=str(args.get("pace") or ""),
                    accent=str(args.get("accent") or ""),
                    **({"exact_voice": True} if explicit_v else {}),
                )
            except Exception as exc:
                if not explicit_v:
                    raise
                return dict(ok=False, error="synthesis_failed", reason=public_error(exc), provider=prov,
                            voice_id=voice, requested_voice=explicit_v)
            provider = tts_meta.get("provider") or prov
            actual = tts_meta.get("voice") or voice
            model = tts_meta.get("model") or (c.settings.fish_audio_model if provider == "fish" else provider)
            facts = dict(provider=provider, voice=actual, voice_id=actual, resolved_voice_id=actual,
                         model=model, requested_voice=explicit_v)
            if not ogg or (explicit_v and actual != voice):
                return dict(facts, ok=False, error="voice_mismatch" if ogg else "empty_audio")
            _v_rec = {
                "provider": str(provider),
                "voice_id": str(actual),
                "requested_voice": str(explicit_v),
                "model": str(model),
                "url": (f"https://fish.audio/m/{actual}" if str(provider) == "fish" and str(actual) else ""),
            }
            _v_list = getattr(c, "synthesized_voices_in_turn", None)
            if isinstance(_v_list, list) and not any(
                x.get("provider") == _v_rec["provider"] and x.get("voice_id") == _v_rec["voice_id"]
                for x in _v_list
            ):
                _v_list.append(_v_rec)
            workspace = bool(args.get("workspace_only"))
            raw_fn = args.get("filename")
            fname = str(raw_fn) if args.get("_canonical_filename") and raw_fn else _tts_filename(raw_fn, workspace, project_output)
            if project_output and not workspace and not fname.startswith(("tmp_", ".")):
                staged_voice = await service.save(ogg, provider, actual, fname)
                return {**staged_voice, **facts}
            dest = c.sandbox.resolve_workspace_path(scope_for(c), fname, is_owner=c.is_owner, for_write=True)
            safe_write_workspace(dest, ogg, root=self._ws_root())
            info_a = await probe_video_info(dest)
            duration = info_a.get("duration")
            return dict(facts, ok=True, path=f"/workspace/{dest.name}", bytes=len(ogg), size_bytes=len(ogg),
                        sha256=hashlib.sha256(ogg).hexdigest(), duration_sec=duration,
                        duration=round(float(duration or 0), 2))

        if method == "download_media":
            src = args.get("source")
            if src is None or str(src).strip() == "":
                raise ValueError("Укажи source (URL YouTube/TikTok/X/Instagram, #msg_id или vault:ID)")
            src_s = str(src).strip()
            is_local_src = isinstance(src, int) or src_s.lstrip("#").isdigit() or src_s.lower().startswith("vault:")
            # Local Telegram/vault attachments use a dedicated higher budget (supports 10-20 photo albums in 1 pass!)
            # instead of burning the 8-call external internet `web` budget (#7371 fix).
            if is_local_src:
                self._consume_rpc_budget("local_media", non_owner_max=24, owner_max=40)
            else:
                self._consume_rpc_budget("web", non_owner_max=12, owner_max=24)
            s0 = max(0.0, float(args.get("start_sec") or 0.0))
            e0 = max(0.0, float(args.get("end_sec") or 0.0))
            max_h = int(args.get("max_height") or 720)
            aud_only = bool(args.get("audio_only", False))
            if hasattr(c.sandbox, "run_media_lifecycle_sweep"):
                try:
                    await c.sandbox.run_media_lifecycle_sweep()
                except Exception:
                    pass
            # 1) Chat message ID or vault:ID
            if is_local_src:
                from ..video_meme import probe_video_info
                from ..video_studio import _ffmpeg_slice_file
                if src_s.lower().startswith("vault:"):
                    vid_i = int(src_s.split(":", 1)[1].strip())
                    item = await self._get_visible_media(vid_i)
                    if not item or not Path(str(item.get("file_path") or "")).is_file():
                        return {"ok": False, "error": f"Медиа vault:{vid_i} не найдено"}
                    src_fp = Path(str(item["file_path"]))
                    raw_b = await asyncio.to_thread(src_fp.read_bytes)
                    ext = src_fp.suffix.lower() or ".bin"
                    plat_s = "vault"
                    title_s = str(item.get("title") or src_fp.name)
                else:
                    mid = int(src_s.lstrip("#"))
                    msg = await c.client.get_messages(c.chat_id, ids=mid)
                    if not msg or not msg.media:
                        return {"ok": False, "error": f"В сообщении #{mid} нет медиа"}
                    _, ext_m, _ = await self._detect_media_meta(msg)
                    ext = f".{_safe_fname(ext_m, 'mp4')[:8].lstrip('.')}"
                    raw_b = await self._download_msg_media(msg, max_bytes=MAX_FILE_BYTES)
                    plat_s = "telegram_chat"
                    title_s = f"msg_{mid}"
                if s0 > 0.05 or e0 > 0.05 or aud_only:
                    with tempfile.TemporaryDirectory(prefix="slavik_chcut_") as td:
                        in_p = Path(td) / f"in{ext}"
                        out_ext = ".ogg" if aud_only else (ext if ext in VIDEO_EXTS else ".mp4")
                        out_p = Path(td) / f"out{out_ext}"
                        in_p.write_bytes(raw_b)
                        if await _ffmpeg_slice_file(in_p, out_p, start_sec=s0, end_sec=e0, audio_only=aud_only):
                            raw_b = out_p.read_bytes()
                            ext = out_ext
                fname = _safe_fname(args.get("filename"), f"dl_{uuid.uuid4().hex[:8]}{ext}")
                if not Path(fname).suffix:
                    fname += ext
                dest = c.sandbox.resolve_workspace_path(scope_for(c), fname, is_owner=c.is_owner, for_write=True)
                safe_write_workspace(dest, raw_b, root=self._ws_root())
                info_m = await probe_video_info(dest)
                return {
                    "ok": True, "path": f"/workspace/{dest.name}", "platform": plat_s, "title": title_s,
                    "duration": round(float(info_m.get("duration") or 0.0), 2),
                    "width": int(info_m.get("width") or 0), "height": int(info_m.get("height") or 0),
                    "has_audio": bool(info_m.get("has_audio", False)), "size_bytes": len(raw_b),
                }
            # 2) External URL (YouTube / TikTok / X / Instagram / Reddit / direct media)
            dl = await download_external_media(
                src_s, cache_dir=c.settings.cache_dir, start_sec=s0, end_sec=e0, max_height=max_h, audio_only=aud_only
            )
            if not dl.get("ok") or not dl.get("path"):
                return dl
            cached_fp = Path(dl["path"])
            ext = cached_fp.suffix.lower() or (".ogg" if aud_only else ".mkv")
            fname = _safe_fname(args.get("filename"), f"{dl.get('platform', 'media')}_{uuid.uuid4().hex[:8]}{ext}")
            if not Path(fname).suffix:
                fname += ext
            dest = c.sandbox.resolve_workspace_path(scope_for(c), fname, is_owner=c.is_owner, for_write=True)
            data_b = await asyncio.to_thread(cached_fp.read_bytes)
            safe_write_workspace(dest, data_b, root=self._ws_root())
            return {
                "ok": True,
                "path": f"/workspace/{dest.name}",
                "cached": bool(dl.get("cached", False)),
                "platform": dl.get("platform", "web"),
                "title": dl.get("title", ""),
                "duration": dl.get("duration", 0.0),
                "width": dl.get("width", 0),
                "height": dl.get("height", 0),
                "vcodec": dl.get("vcodec", ""),
                "has_audio": dl.get("has_audio", False),
                "size_bytes": len(data_b),
                "backend": dl.get("backend", ""),
            }

        if method == "search_music":
            self._consume_rpc_budget("web", non_owner_max=12, owner_max=24)
            return await search_music_tracks(
                str(args.get("query") or ""),
                limit=int(args.get("limit") or 6),
                source=str(args.get("source") or "youtube"),
                max_duration_sec=int(args.get("max_duration_sec") or 900),
            )

        if method == "download_audio":
            self._consume_rpc_budget("web", non_owner_max=12, owner_max=24)
            q_or_u = str(args.get("query_or_url") or args.get("source") or args.get("query") or "").strip()
            if not q_or_u:
                raise ValueError("Укажи query_or_url (ссылку YouTube/SoundCloud/TikTok/IG/X/MP3 или поисковый запрос трека)")
            if hasattr(c.sandbox, "run_media_lifecycle_sweep"):
                try:
                    await c.sandbox.run_media_lifecycle_sweep()
                except Exception:
                    pass
            dl = await download_audio_track(
                q_or_u,
                cache_dir=c.settings.cache_dir,
                start_sec=max(0.0, float(args.get("start_sec") or 0.0)),
                end_sec=max(0.0, float(args.get("end_sec") or 0.0)),
                source=str(args.get("platform") or args.get("source_platform") or "youtube"),
            )
            if not dl.get("ok") or not dl.get("path"):
                return dl
            cached_fp = Path(dl["path"])
            ext = cached_fp.suffix.lower() or ".ogg"
            raw_fn = str(args.get("filename") or "").strip()
            if raw_fn:
                stem_fn = Path(_safe_fname(raw_fn, f"track_{uuid.uuid4().hex[:8]}")).stem
                fname = f"{stem_fn}{ext}"
            else:
                fname = f"track_{uuid.uuid4().hex[:8]}{ext}"
            dest = c.sandbox.resolve_workspace_path(scope_for(c), fname, is_owner=c.is_owner, for_write=True)
            data_b = await asyncio.to_thread(cached_fp.read_bytes)
            safe_write_workspace(dest, data_b, root=self._ws_root())
            return {
                "ok": True,
                "path": f"/workspace/{dest.name}",
                "cached": bool(dl.get("cached", False)),
                "platform": dl.get("platform", "youtube"),
                "title": dl.get("title", ""),
                "url": dl.get("source_url") or dl.get("canonical_url") or "",
                "duration": dl.get("duration", 0.0),
                "size_bytes": len(data_b),
                "backend": dl.get("backend", ""),
            }

        if method == "inspect_video":
            self._consume_rpc_budget("vision", non_owner_max=10, owner_max=20)
            return await self._do_inspect_video(
                message_id=int(args.get("message_id") or 0),
                url=str(args.get("url") or "").strip(),
                file_path=str(args.get("file_path") or "").strip(),
                media_id=int(args.get("media_id") or 0),
                start_sec=float(args.get("start_sec") or 0.0),
                end_sec=float(args.get("end_sec") or 0.0),
                question=str(args.get("question") or ""),
            )

        if method == "youtube_find_windows":
            self._consume_rpc_budget("web", non_owner_max=12, owner_max=24)
            return await find_youtube_timecode_windows(
                str(args.get("url") or ""),
                str(args.get("query") or ""),
                window_sec=float(args.get("window_sec") or 30.0),
                max_hits=int(args.get("max_hits") or 5),
            )

        if method == "fetch_synced_lyrics":
            self._consume_rpc_budget("web", non_owner_max=12, owner_max=24)
            from ..archive_clips import fetch_synced_lyrics
            return await fetch_synced_lyrics(str(args.get("title") or ""), str(args.get("artist") or ""))

        if method == "trim_to_words":
            # any clip cut to exactly the given words by OpenRouter word timestamps (08.12, #4695)
            from ..archive_clips import make_hooks, trim_to_words
            fp, _raw = self._read_ws_file(str(args.get("path") or ""), max_bytes=48 * 1024 * 1024)
            raw_dst = str(args.get("dst") or "").strip()
            if raw_dst.startswith("/workspace/"):
                raw_dst = raw_dst[len("/workspace/"):]
            elif "/" in raw_dst:
                raw_dst = Path(raw_dst).name
            fname = _safe_fname(raw_dst, f"{fp.stem}_trim.mp4")
            dest = c.sandbox.resolve_workspace_path(scope_for(c), fname, is_owner=c.is_owner, for_write=True)
            hooks = make_hooks(c.llm)
            res = await trim_to_words(fp, str(args.get("text") or ""), dest, word_times=c.llm.word_times,
                                      stt=hooks["stt"])
            if res.get("ok"):
                res["path"] = f"/workspace/{dest.name}"
            return res

        if method == "fetch_archive_words":
            # One RPC for a whole phrase/dialogue (not one download_media per word: those cap at 8 a turn)
            self._consume_rpc_budget("web", non_owner_max=12, owner_max=24)
            from .toster_archive import TosterArchive, chat_allowed as _ta_ok
            from ..archive_clips import make_hooks, prepare_word_clips

            extra = ""
            try:
                extra = str(await c.db.get_setting("toster_archive_chats", "") or "")
            except Exception:
                extra = ""
            if not _ta_ok(c.settings, int(c.chat_id), extra_chats=extra):
                return {"ok": False, "error": "архив Тостера доступен только в фандомных чатах"}
            arch = TosterArchive.get(str(getattr(c.settings, "toster_archive_db", "")))
            if not arch.available():
                return {"ok": False, "error": "архив Тостера сейчас недоступен"}
            lines_in = args.get("lines")
            if not isinstance(lines_in, list) or not lines_in:
                lines_in = [{"speaker": str(args.get("speaker") or ""), "text": str(args.get("text") or "")}]
            lines = [{"speaker": str((x or {}).get("speaker") or ""), "text": str((x or {}).get("text") or "")}
                     for x in lines_in[:12] if isinstance(x, dict)]
            ws_root = self._ws_root()

            def _write(name: str, data: bytes) -> str:
                dest = c.sandbox.resolve_workspace_path(scope_for(c), name, is_owner=c.is_owner, for_write=True)
                safe_write_workspace(dest, data, root=ws_root)
                return f"/workspace/{dest.name}"

            hooks = make_hooks(c.llm, c.fish if (c.fish and getattr(c.fish, "available", False)) else None)

            allow_tts = bool(args.get("tts_fill", True)) and bool(c.chat.get("allow_voice", 1))
            from ..archive_clips import load_used_clips, save_used_clips
            cache_root = Path(c.settings.cache_dir)
            avoid = load_used_clips(cache_root, int(c.chat_id)) if args.get("fresh") else []
            res = await prepare_word_clips(
                arch, lines, write=_write, stt=hooks["stt"] if args.get("verify", True) else None,
                tts=hooks["tts"] if allow_tts else None, cache_dir=cache_root, tts_fill=allow_tts,
                locate=hooks["locate"], confirm=hooks.get("confirm"), avoid=avoid,
            )
            # «другие моменты» next time: this mashup's clips plus what was avoided now (several retries in a row)
            save_used_clips(cache_root, int(c.chat_id), res.get("clips") or [], keep=avoid)
            return res

        if method == "mark_bad_archive_clip":
            from ..archive_clips import mark_bad_speaker
            from .toster_archive import chat_allowed as _ta_ok
            extra = str(await c.db.get_setting("toster_archive_chats", "") or "") if c.db else ""
            if not _ta_ok(c.settings, int(c.chat_id), extra_chats=extra):
                return {"ok": False, "error": "архив Тостера доступен только в чатах фандома ТостерСкрипт"}
            return mark_bad_speaker(
                Path(c.settings.cache_dir),
                str(args.get("video_id") or ""),
                float(args.get("start_sec") or 0.0),
                str(args.get("speaker") or ""),
                reason=str(args.get("reason") or ""),
            )

        if method == "verify_mashup_speakers":
            from .archive_mashup import verify_mashup_speakers_async
            return await verify_mashup_speakers_async(
                args.get("clips"),
                read_ws_file=self._read_ws_file,
                llm=c.llm,
                db=c.db,
                chat=c.chat,
                settings=c.settings,
            )

        if method == "toster_archive_query":
            from .toster_archive import exec_toster_archive
            return await exec_toster_archive(c, args)

        if method == "search_voices":
            from ..fish_voice import search_toster_cast_voices
            from .toster_archive import chat_allowed as _ta_chat_allowed

            q_v = str(args.get("query") or "").strip()
            lang_v = str(args.get("language") or "ru").strip()
            lim_v = max(1, min(20, int(args.get("limit") or 8)))
            toster_chat = _ta_chat_allowed(c.settings, int(c.chat_id))
            all_cast = search_toster_cast_voices("")
            cast_hits = search_toster_cast_voices(q_v) if (toster_chat or q_v) else []
            if not toster_chat and len(cast_hits) == len(all_cast) and not any(
                k in q_v.lower() for k in ("тостер", "toster", "нейрошоу", "нейромафи", "мафия", "фандом")
            ):
                cast_hits = []
            live_hits: list[dict[str, Any]] = []
            if c.fish and getattr(c.fish, "available", False):
                try:
                    live_hits = await c.fish.search(query=q_v, language=lang_v, limit=lim_v)
                except Exception:
                    live_hits = []
            seen_ids = {h["voice_id"] for h in cast_hits}
            merged = list(cast_hits) + [h for h in live_hits if h["voice_id"] not in seen_ids]
            return {
                "ok": True,
                "model": c.settings.fish_audio_model,
                "is_toster_fandom_chat": toster_chat,
                "count": len(merged[:lim_v]),
                "voices": merged[:lim_v],
            }

        if method in ("kimo_status", "kimo_tools", "kimo_describe", "kimo_call", "kimo_reset"):
            from ..kimo_mcp import get_kimo_manager

            km = get_kimo_manager()
            ws_root = self._ws_root()
            if method == "kimo_status":
                return await km.status(c.chat_id, c.is_owner, ws_root)
            if method == "kimo_reset":
                return await km.reset_session(c.chat_id, c.is_owner)
            if method == "kimo_tools":
                return await km.list_or_search_tools(
                    c.chat_id,
                    c.is_owner,
                    ws_root,
                    query=str(args.get("query") or ""),
                    limit=int(args.get("limit") or 15),
                )
            if method == "kimo_describe":
                tgt = str(args.get("name") or args.get("tool") or "").strip()
                _kimo_groups = {
                    "project", "timeline", "animate", "effects", "masks", "text", "graphics",
                    "vfx3d", "tracking", "color_grade", "color_science", "scopes", "audio", "output",
                }
                desc_arg = {"group": tgt} if tgt in _kimo_groups else {"action": tgt}
                return await km.call_tool(c.chat_id, c.is_owner, ws_root, "kimo_describe", desc_arg)
            # kimo_call: runs any of Kimo's 550+ commands with strict /workspace path confinement
            t_name = str(args.get("tool") or args.get("name") or "").strip()
            t_args = args.get("arguments") if isinstance(args.get("arguments"), dict) else {}
            return await km.call_tool(c.chat_id, c.is_owner, ws_root, t_name, t_args)

        if method == "download_chat_media":
            mid = int(args.get("msg_id") or 0)
            msg = await c.client.get_messages(c.chat_id, ids=mid)
            if not msg or not msg.media:
                raise ValueError(f"В сообщении #{mid} нет медиа")
            _, ext, _ = await self._detect_media_meta(msg)
            if "length" in args or "offset" in args:
                await attach_project_messages(c, [msg])
                from .primitives import read_document_range
                doc = getattr(msg.media, "document", None)
                if doc is None:
                    raise ValueError("Диапазон доступен только для документов")
                raw = await read_document_range(c.client, doc, int(args.get("offset", 0)), int(args["length"]))
            else:
                raw = await self._download_msg_media(msg, max_bytes=MAX_FILE_BYTES)
            fname = _safe_fname(args.get("filename"), f"msg_{mid}.{_safe_fname(ext, 'bin')[:8]}")
            dest = c.sandbox.resolve_workspace_path(scope_for(c), fname, is_owner=c.is_owner, for_write=True)
            safe_write_workspace(dest, raw, root=self._ws_root())
            return f"/workspace/{dest.name}"

        if method in ("list_avatars", "download_avatar", "download_avatars", "make_ref_board"):
            from ..avatar_catalog import catalog_for
            from ..reference_boards import reference_board
            catalog = catalog_for(self)
            user = str(args.get("user_ref") or "sender")
            if method == "list_avatars":
                return await catalog.list_avatars(user, args.get("limit", 12), args.get("cursor", ""))
            if method == "make_ref_board":
                refs = args.get("refs") or []
                if len(refs) not in (2, 3):
                    raise ValueError("reference_board: 2 or 3 images")
                images = []
                for ref in refs:
                    if ref.startswith(("avatar:", "A-")):
                        images.append((await catalog.resolve(ref))[2])
                    elif ref.startswith("img#"):
                        images.append(c.observation_store.read(ref))
                    else:
                        images.append(self._read_ws_file(ref.removeprefix("ws:"))[1])
                raw, meta = await asyncio.to_thread(reference_board, images, args.get("labels"),
                                                    layout=args.get("layout", "row"), tile_px=args.get("tile_px"))
                path = self._write_ref(_safe_fname(args.get("output"), f"board_{uuid.uuid4().hex[:8]}.jpg"), raw)
                return dict(meta, path=path)
            if method == "download_avatars":
                return [await self._sandbox_rpc("download_avatar", {"ref": ref}) for ref in args["refs"]]
            addr = args.get("ref") or (user if user.startswith(("avatar:", "A-")) else f"avatar:{user}/{args.get('index', 0)}")
            uid, pid, data, _, _ = await catalog.resolve(addr)
            return self._write_ref(_safe_fname(args.get("filename"), f"avatar_{uid}_{pid or 'all'}.jpg"), data)

        if method == "send_video" or (
            method == "send_file"
            and not bool(args.get("voice_note", False))
            and not bool(args.get("as_document", False))
            and not bool(args.get("as_gif", False))
            and (
                Path(str(args.get("path") or "")).suffix.lower() in VIDEO_EXTS
                or bool(args.get("as_circle", False))
            )
        ):
            fp, raw_v = browser_file or self._read_ws_file(str(args.get("path") or ""))
            cap = str(args.get("caption") or "").strip()[:1000] or None
            as_circle = bool(args.get("as_circle", False))
            as_gif = bool(args.get("as_gif", False))
            as_doc = bool(args.get("as_document", False))
            codec_s = str(args.get("codec") or "h264").strip().lower()
            spoiler_b = bool(args.get("spoiler", False))
            custom_fn = str(args.get("filename") or "").strip()

            # Non-MP4 containers explicitly sent via send_file without circle/gif default to document unless method=='send_video'
            if method == "send_file" and not as_circle and not as_gif and fp.suffix.lower() in (".mkv", ".webm", ".avi"):
                as_doc = True

            # Stage private host copy (protects against symlink TOCTOU)
            with tempfile.TemporaryDirectory(prefix="slavik_sv_") as td:
                priv_fp = Path(td) / _safe_fname(fp.name, "video.mp4")
                priv_fp.write_bytes(raw_v)
                qa = await preflight_verify_media(priv_fp)
                from ..flight import record
                record("video.preflight",qa,artifact=hashlib.sha256(raw_v).hexdigest(),ok=qa.get("ok"))
                if not qa.get("ok") and not bool(args.get("skip_preflight", False)):
                    # Warn only on hard-broken videos (zero duration / missing stream)
                    if not (qa.get("info") or {}).get("vcodec") and fp.suffix.lower() in VIDEO_EXTS:
                        return {"ok": False, "preflight_failed": True, "warnings": qa.get("warnings"), "error": "; ".join(qa.get("warnings") or ["Битый видеофайл"])}
                prep = await prepare_telegram_video(
                    priv_fp,
                    as_circle=as_circle,
                    as_gif=as_gif,
                    as_document=as_doc,
                    codec=codec_s,
                    filename=custom_fn or fp.name,
                )
            if not prep.get("ok"):
                return {"ok": False, "error": prep.get("error") or "Не удалось подготовить видео"}

            data_out: bytes = prep["data"]
            out_fname = _safe_fname(prep.get("filename") or fp.name, "video.mp4")
            f_sha = hashlib.sha256(data_out).hexdigest()
            if f_sha in c.sent_file_hashes_in_turn:
                return {
                    "ok": False,
                    "already_sent": True,
                    "error": f"Видео '{out_fname}' с таким же SHA-256 уже отправлено в этом ходе.",
                }
            # Mandatory fail-closed MediaEgressGate across multi-frame sampling
            if not c.chat.get("allow_nsfw", 0):
                await self._assert_media_safe(data_out, label=f"repl_video:{out_fname}")

            is_doc_upload = bool(as_doc and not prep.get("is_video_sticker"))
            if is_doc_upload and self.is_chat_docs_forbidden(c.chat_id):
                return {
                    "ok": False,
                    "docs_forbidden": True,
                    "error": "В этом чате запрещена отправка документов (ChatSendDocsForbidden) — отправь видео инлайн через send_video(..., as_document=False).",
                }
            self._check_media_send_budget()
            bio = io.BytesIO(data_out)
            bio.name = out_fname
            dur_i = int(prep.get("duration") or 1)
            w_i = int(prep.get("width") or 640)
            h_i = int(prep.get("height") or 360)
            thumb_b = prep.get("thumb") or None

            _req_rt_v = int(args.get("reply_to") or 0)
            if _req_rt_v > 0 and getattr(c, "db", None) is not None:
                _rt_row_v = await c.db.get_message_by_id(c.chat_id, _req_rt_v)
                if _rt_row_v and bool(_rt_row_v.get("is_bot")):
                    return {"ok": False, "error": f"Нельзя отправлять видео реплаем на своё сообщение #{_req_rt_v}. Укажи #msg_id нужного участника."}
            _eff_rt_v = (_req_rt_v if _req_rt_v > 0 else (c.delivery_reply or None))
            _send_kw: dict[str, Any] = {
                "caption": (None if as_circle else cap),
                "reply_to": _eff_rt_v,
                "action": ("record-round" if as_circle else ("document" if is_doc_upload else "video")),
                "allow_tg_links": bool(c.chat.get("allow_tg_links", 1)),
                "thread_id": c.delivery_topic,
                "thumb": thumb_b,
                "spoiler": spoiler_b,
            }
            if as_circle:
                _send_kw["video_note"] = True
                _send_kw["supports_streaming"] = True
                _send_kw["attributes"] = [DocumentAttributeVideo(duration=dur_i, w=w_i, h=h_i, round_message=True, supports_streaming=True)]
            elif as_gif:
                _send_kw["nosound_video"] = False
                _send_kw["supports_streaming"] = True
                _send_kw["attributes"] = [DocumentAttributeAnimated()]
            elif is_doc_upload:
                _send_kw["force_document"] = True
            elif not prep.get("is_video_sticker"):
                _send_kw["supports_streaming"] = True
                _send_kw["attributes"] = [DocumentAttributeVideo(duration=dur_i, w=w_i, h=h_i, supports_streaming=True)]

            sent_id = await c.sender.send_file_safe(c.client, c.chat_id, bio, **_send_kw)
            if browser_file and not sent_id:
                return {"ok": False, "error": "Telegram не вернул message_id для отправленного файла."}
            self._record_media_send()
            c.sent_file_hashes_in_turn.add(f_sha)
            c.sent_media_in_turn = True
            c.replied_in_turn = True
            c.replied_to_trigger_in_turn = True
            mtype = "video_note" if as_circle else ("gif" if as_gif else ("document" if is_doc_upload else "video"))
            if getattr(c, "ledger", None) is not None and hasattr(c.ledger, "record_artifact"):
                c.ledger.record_artifact(
                    kind=mtype,
                    msg_id=int(sent_id or 0),
                    path=out_fname,
                    recipient_msg_id=int(_eff_rt_v or 0),
                )
            from .archive_mashup import record_sent_mashup_manifest
            saved_desc = f"Видео из браузера ({out_fname})" if browser_file else record_sent_mashup_manifest(
                fp,
                sent_id=int(sent_id or 0),
                out_fname=out_fname,
                dur_i=dur_i,
                w_i=w_i,
                h_i=h_i,
                cap=cap or "",
                ws_root=self._ws_root(),
                safe_write_fn=lambda p, b: safe_write_workspace(p, b, root=self._ws_root()),
            )
            record("video.delivery",dict(sent_id=sent_id,format=mtype,duration=dur_i,width=w_i,height=h_i),
                   artifact=f_sha,ok=bool(sent_id))
            await self._record_bot_media(sent_id, mtype, saved_desc, caption=cap or "")
            return {
                "ok": True,
                "sent_msg_id": sent_id,
                "filename": out_fname,
                "kind": mtype,
                "duration": dur_i,
                "width": w_i,
                "height": h_i,
                "reencoded": bool(prep.get("reencoded", False)),
                "preflight_warnings": qa.get("warnings") or [],
            }

        if method in ("send_photo", "send_file"):
            fp, data = browser_file or self._read_ws_file(str(args.get("path") or ""))
            cap = str(args.get("caption") or "").strip()[:1000] or None
            is_voice = bool(args.get("voice_note", False))
            if is_voice and not c.chat.get("allow_voice", 1):
                raise RuntimeError("Голосовые выключены в этом чате")
            voice_requested = is_voice
            is_voice = (voice_requested and data.startswith(b"OggS") and b"OpusHead" in data[:512]
                        and b"theora" not in data[:512].lower())
            f_sha = hashlib.sha256(data).hexdigest()
            if f_sha in c.sent_file_hashes_in_turn:
                return {
                    "ok": False,
                    "already_sent": True,
                    "error": f"Файл '{fp.name}' с таким же SHA-256 уже отправлен в этом ходе.",
                }
            if not is_voice:
                await self._assert_media_safe(data, label=f"repl:{fp.name}")
            img_mime = ""
            is_raw_gif = False
            if not is_voice:
                if data[:8] == b"\x89PNG\r\n\x1a\n":
                    img_mime = "image/png"
                elif data[:3] == b"\xff\xd8\xff":
                    img_mime = "image/jpeg"
                elif len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
                    img_mime = "image/webp"
                elif data[:6] in (b"GIF87a", b"GIF89a"):
                    is_raw_gif = True
            # Auto-convert animated .gif to muted faststart H.264 MP4 when sent via send_file/send_photo
            # (unless as_document=True), so Telegram plays it smoothly inline instead of a dead static document!
            force_original = bool(args.get("as_document"))
            if is_raw_gif and not force_original and not is_voice:
                ff_g = shutil.which("ffmpeg") or "/usr/bin/ffmpeg"
                if Path(ff_g).is_file():
                    with tempfile.TemporaryDirectory(prefix="slavik_gif2mp4_") as td_g:
                        in_g = Path(td_g) / "in.gif"
                        out_g = Path(td_g) / "out.mp4"
                        in_g.write_bytes(data)
                        proc_g = await asyncio.create_subprocess_exec(
                            ff_g, "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                            "-i", str(in_g), "-movflags", "+faststart", "-pix_fmt", "yuv420p",
                            "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2", "-an", str(out_g),
                            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                        )
                        try:
                            await asyncio.wait_for(proc_g.wait(), timeout=25.0)
                        except asyncio.TimeoutError:
                            proc_g.kill()
                        if proc_g.returncode == 0 and out_g.is_file() and out_g.stat().st_size > 256:
                            data = out_g.read_bytes()
                            fp = fp.with_suffix(".mp4")
                            args = dict(args, as_gif=True)
            is_gif_video = (
                method in ("send_file", "send_photo")
                and not is_voice
                and bool(args.get("as_gif", False))
                and ((len(data) >= 8 and data[4:8] == b"ftyp") or fp.suffix.lower() in (".mp4", ".mov", ".m4v"))
            )
            is_doc_upload = (method == "send_file") and not is_voice and (force_original or not img_mime) and not is_gif_video
            if is_doc_upload and self.is_chat_docs_forbidden(c.chat_id):
                return {
                    "ok": False,
                    "docs_forbidden": True,
                    "error": (
                        "В этом чате администраторы Telegram запретили отправку файлов/документов (ChatSendDocsForbidden). "
                        "Доступна отправка текстом или картинкой (send_photo)."
                    ),
                }
            # Check budget BEFORE sending, consume ONLY AFTER Telegram accepts the upload!
            self._check_media_send_budget()
            bio = io.BytesIO(data)
            custom_fn = str(args.get("filename") or "").strip()
            bio.name = _safe_fname(custom_fn or fp.name, "file.bin")
            act = "record-audio" if is_voice else ("video" if is_gif_video else ("photo" if method == "send_photo" else "document"))
            _req_rt_f = int(args.get("reply_to") or 0)
            if _req_rt_f > 0 and getattr(c, "db", None) is not None:
                _rt_row_f = await c.db.get_message_by_id(c.chat_id, _req_rt_f)
                if _rt_row_f and bool(_rt_row_f.get("is_bot")):
                    return {"ok": False, "error": f"Нельзя отправлять файл реплаем на своё сообщение #{_req_rt_f}. Укажи #msg_id нужного участника."}
            _eff_rt_f = (_req_rt_f if _req_rt_f > 0 else (c.delivery_reply or None))
            _ws_path_snap = str(args.get("path") or f"/workspace/{fp.name}")[:300]
            _recipe_snap = (
                "\n\n# --- cell ---\n".join(c.repl_code_history[-8:])[:24000]
                if c.repl_code_history
                else c.last_repl_code
            )
            _title_arg = str(args.get("title") or "").strip()[:120]
            _perf_arg = str(args.get("performer") or "").strip()[:120]
            _replace_mid = int(args.get("replace_msg_id") or 0)
            _data_snap = bytes(data)
            _fname_snap = bio.name

            if _replace_mid > 0:
                if c.client is None:
                    return {"ok": False, "error": "Telegram-клиент недоступен для замены файла."}
                _own_ok = False
                if getattr(c, "db", None) is not None and hasattr(c.db, "get_message_by_id"):
                    _r_row = await c.db.get_message_by_id(c.chat_id, _replace_mid)
                    if _r_row:
                        _own_ok = bool(_r_row.get("is_bot"))
                if not _own_ok:
                    try:
                        _me_r = await c.client.get_me()
                        _m_r = await c.client.get_messages(c.chat_id, ids=_replace_mid)
                        if _m_r and _me_r and int(getattr(_m_r, "sender_id", 0) or 0) == int(_me_r.id):
                            _own_ok = True
                    except Exception:
                        pass
                if not _own_ok:
                    return {
                        "ok": False,
                        "error": f"Нельзя заменить чужое сообщение #{_replace_mid} — можно обновлять только свой ранее отправленный файл.",
                    }

            bio_now = io.BytesIO(_data_snap)
            bio_now.name = _fname_snap
            try:
                _send_kw: dict[str, Any] = {
                    "caption": cap,
                    "reply_to": _eff_rt_f,
                    "voice_note": is_voice,
                    "action": act,
                    "allow_tg_links": bool(c.chat.get("allow_tg_links", 1)),
                    "thread_id": c.delivery_topic,
                }
                if force_original:
                    _send_kw["force_document"] = True
                if is_gif_video:
                    # In Telethon, nosound_video=True PREVENTS Telegram from treating silent MP4 as a GIF!
                    # Passing nosound_video=False + DocumentAttributeAnimated() delivers a true auto-looping inline GIF.
                    _send_kw["nosound_video"] = False
                    _send_kw["supports_streaming"] = True
                    _send_kw["attributes"] = [DocumentAttributeAnimated()]
                elif not is_voice and fp.suffix.lower() in AUDIO_EXTS:
                    from ..video_meme import probe_video_info
                    with tempfile.TemporaryDirectory(prefix="slavik_audp_") as td_a:
                        tmp_a = Path(td_a) / bio_now.name
                        tmp_a.write_bytes(_data_snap)
                        ai = await probe_video_info(tmp_a)
                    dur_a = max(1, int(round(float(ai.get("duration") or 1.0))))
                    _send_kw["attributes"] = [
                        DocumentAttributeAudio(
                            duration=dur_a,
                            voice=False,
                            title=(_title_arg or fp.stem),
                            performer=(_perf_arg or c.settings.bot_name),
                        )
                    ]
                    _send_kw["action"] = "record-audio"
                if _replace_mid > 0:
                    _edit_kw: dict[str, Any] = {"file": bio_now}
                    if cap is not None:
                        _edit_kw["text"] = cap
                    if force_original:
                        _edit_kw["force_document"] = True
                    if "attributes" in _send_kw:
                        _edit_kw["attributes"] = _send_kw["attributes"]
                    edited_msg = await c.sender.run_action_safe(
                        c.chat_id,
                        lambda: c.client.edit_message(c.chat_id, _replace_mid, **_edit_kw),
                    )
                    sent_id = int(getattr(edited_msg, "id", 0) or _replace_mid)
                else:
                    sent_id = await c.sender.send_file_safe(c.client, c.chat_id, bio_now, **_send_kw)
                if getattr(c, "ledger", None) is not None and hasattr(c.ledger, "record_artifact"):
                    _ext_a = fp.suffix.lower()
                    _akind = (
                        "3d_mesh_obj" if _ext_a in (".obj", ".stl", ".glb", ".gltf")
                        else ("voice_ogg" if is_voice else ("gif" if is_gif_video else ("image_png" if method == "send_photo" else f"file_{_ext_a.lstrip('.') or 'bin'}")))
                    )
                    c.ledger.record_artifact(
                        kind=_akind,
                        msg_id=int(sent_id or 0),
                        path=bio_now.name,
                        recipient_msg_id=int(_eff_rt_f or 0),
                    )
            except Exception as send_err:
                err_sig = f"{type(send_err).__name__}: {send_err}".lower()
                if any(k in err_sig for k in ("chatsenddocsforbidden", "chat_send_docs_forbidden", "send_docs", "send documents")):
                    self.mark_chat_docs_forbidden(c.chat_id)
                    return {
                        "ok": False,
                        "docs_forbidden": True,
                        "error": (
                            "В этом чате администраторы Telegram запретили отправку файлов/документов (ChatSendDocsForbidden). "
                            "Доступна отправка текстом или картинкой (send_photo)."
                        ),
                    }
                if any(k in err_sig for k in ("chatsendmediaforbidden", "chat_send_media_forbidden", "chatsendphotosforbidden")):
                    return {
                        "ok": False,
                        "media_forbidden": True,
                        "error": f"В этом чате Telegram запретил отправку данного типа медиа ({type(send_err).__name__}). Ответь текстом.",
                    }
                raise
            if not sent_id:
                return {"ok": False, "error": "missing_telegram_message_id"}
            self._record_media_send()
            mtype = "voice" if is_voice else ("gif" if is_gif_video else ("photo" if method == "send_photo" else "document"))
            if img_mime and mtype == "document" and not force_original:
                mtype = "photo"
            from ..flight import record
            record("file.delivery", dict(sent_id=sent_id, format=mtype, name=bio_now.name, size=len(_data_snap), replaced=bool(_replace_mid)), artifact=f_sha, ok=bool(sent_id))
            voices_used: list[dict[str, Any]] = []
            _is_av_file = is_voice or fp.suffix.lower() in (AUDIO_EXTS | {".mp4", ".mov", ".mkv", ".webm"})
            if _is_av_file:
                _seen_vp: set[tuple[str, str]] = set()
                for _vr in list(getattr(c, "synthesized_voices_in_turn", None) or ()):
                    if isinstance(_vr, dict) and _vr.get("voice_id"):
                        _k = (str(_vr.get("provider") or ""), str(_vr.get("voice_id") or ""))
                        if _k not in _seen_vp:
                            _seen_vp.add(_k)
                            voices_used.append(dict(_vr))
                _pr_rt = getattr(c, "project_runtime", None)
                _pr_reg = getattr(_pr_rt, "registry", None) if _pr_rt is not None else None
                if _pr_reg is not None and hasattr(_pr_reg, "list_artifacts"):
                    try:
                        for _ar in _pr_reg.list_artifacts():
                            if isinstance(_ar, dict) and _ar.get("producer") == "voice" and _ar.get("voice_id"):
                                _prov_a = str(_ar.get("provider") or "")
                                _vid_a = str(_ar.get("voice_id") or "")
                                if (_prov_a, _vid_a) not in _seen_vp:
                                    _seen_vp.add((_prov_a, _vid_a))
                                    voices_used.append({
                                        "provider": _prov_a,
                                        "voice_id": _vid_a,
                                        "requested_voice": "",
                                        "model": "",
                                        "url": (f"https://fish.audio/m/{_vid_a}" if _prov_a == "fish" else ""),
                                    })
                    except Exception:
                        pass
            _voice_desc_suffix = ""
            if voices_used:
                _v_bits = [
                    (f"{v['provider']}:{v['voice_id']}" + (f" ({v['url']})" if v.get("url") else ""))
                    for v in voices_used[:8]
                ]
                _voice_desc_suffix = " | голоса: " + ", ".join(_v_bits)
            if mtype == "document":
                sz_lbl = f"{len(_data_snap) / 1024.0:.1f} КБ" if len(_data_snap) >= 1024 else f"{len(_data_snap)} Б"
                preview_ln = ""
                ext_d = Path(bio_now.name or "").suffix.lower()
                if len(_data_snap) <= 262_144 and ext_d in (".txt", ".md", ".csv", ".tsv", ".json", ".yaml", ".yml", ".py", ".js", ".ts", ".html", ".css", ".log", ".ini", ".cfg", ".toml", ".sql"):
                    try:
                        txt_p = _data_snap[:4096].decode("utf-8", errors="ignore")
                        preview_ln = next((ln.strip() for ln in txt_p.splitlines() if ln.strip()), "")[:140]
                    except Exception:
                        preview_ln = ""
                saved_desc = f"файл: {bio_now.name} ({sz_lbl})" + (f" | {preview_ln}" if preview_ln else "") + _voice_desc_suffix
            else:
                saved_desc = (f"Из браузера ({bio_now.name})" if browser_file else f"Создано в python_repl ({bio_now.name})") + _voice_desc_suffix
            if _replace_mid > 0 and getattr(c, "db", None) is not None and hasattr(c.db, "update_message_media_desc"):
                try:
                    await c.db.update_message_media_desc(c.chat_id, int(sent_id), saved_desc)
                except Exception:
                    pass
            else:
                await self._record_bot_media(sent_id, mtype, saved_desc, caption=cap or "")
            if img_mime and sent_id and getattr(c, "db", None) is not None and hasattr(c.db, "record_chat_visual"):
                try:
                    from ..media_gate import compute_dhash
                    dh_sp = await asyncio.to_thread(compute_dhash, _data_snap)
                    await c.db.record_chat_visual(
                        c.chat_id, msg_id=int(sent_id), thread_id=int(c.delivery_topic or c.thread_id or 0),
                        sender_id=0, is_bot=True,
                        sha256=hashlib.sha256(_data_snap).hexdigest(), dhash=dh_sp,
                    )
                except Exception:
                    pass
            # Non-blocking async L0 media_desc enrichment (v5.1: NEVER stalls send_photo RPC synchronously!)
            if not browser_file and img_mime and c.llm is not None and len(_data_snap) <= 6_000_000 and sent_id:
                async def _bg_describe_sent(_sid: int = int(sent_id), _raw: bytes = _data_snap, _mime: str = img_mime, _bname: str = bio_now.name) -> None:
                    try:
                        from ..llm import resolve_vision_model
                        vis_mdl = await resolve_vision_model(c.db, c.chat, c.settings)
                        vis_s = (
                            await asyncio.wait_for(
                                c.llm.vision_describe(
                                    _raw,
                                    mime_type=_mime,
                                    prompt=(
                                        "Кратко и точно опиши картинку/график на русском (2–3 предложения): "
                                        "заголовок, тип сцены/графика, текст на картинке и ключевые детали."
                                    ),
                                    model=vis_mdl,
                                ),
                                timeout=15.0,
                            )
                            or ""
                        ).strip()
                        if vis_s:
                            await c.db.update_message_media_desc(c.chat_id, _sid, f"Создано в python_repl ({_bname}): {vis_s[:650]}")
                    except Exception as ve:
                        log.debug("Async auto-vision for repl %s skipped: %s", _bname, ve)

                try:
                    asyncio.create_task(_bg_describe_sent())
                except Exception:
                    pass
            already_sent_media = bool(c.sent_media_in_turn or c.replied_in_turn or c.sent_texts_in_turn)
            c.sent_media_in_turn = True
            c.sent_file_hashes_in_turn.add(f_sha)
            _log_tag = f"{bio_now.name} (#{sent_id})"
            if _log_tag not in c.sent_files_log_in_turn:
                c.sent_files_log_in_turn.append(_log_tag)
            if sent_id:
                c.verified_msg_ids.add(int(sent_id))
                record_call_effect("sent_media_ids", [int(sent_id)])
                # v6.0 Artifact Versioning: persist exact recipe_code & file_path for future surgical revisions!
                if not browser_file and c.memory_engine is not None:
                    try:
                        _art_meta: dict[str, Any] = {"filename": bio_now.name, "media_type": mtype, "bytes": len(_data_snap), "owner_only": bool(c.is_owner)}
                        if voices_used:
                            _art_meta["voices_used"] = voices_used[:12]
                        await c.memory_engine.record_artifact_version(
                            chat_id=c.chat_id,
                            artifact_key=fp.stem[:64] or "artifact",
                            file_path=_ws_path_snap,
                            recipe_code=_recipe_snap,
                            msg_id=int(sent_id),
                            meta=_art_meta,
                        )
                    except Exception as ae:
                        log.warning("record_artifact_version failed: %s", ae)
            if cap:
                c.sent_media_caption_in_turn = True
                if cap not in c.sent_texts_in_turn:
                    c.sent_texts_in_turn.append(cap)
            if not _replace_mid and already_sent_media and c.quotas is not None and hasattr(c.quotas, "record_extra_outgoing"):
                try:
                    await c.quotas.record_extra_outgoing(c.chat_id, delta_msg=1)
                except Exception:
                    pass
            out_send: dict[str, Any] = {"ok": True, "sent_msg_id": sent_id, "caption_sent": bool(cap)}
            if method == "send_file":
                audio = fp.suffix.lower() in AUDIO_EXTS and not force_original and not is_gif_video
                out_send["delivered_as"] = "voice_note" if is_voice else "audio" if audio else mtype
                if voice_requested and not is_voice:
                    out_send["voice_note_fallback_reason"] = "not_ogg_opus"
            if _replace_mid > 0:
                out_send["replaced_msg_id"] = int(sent_id)
            return out_send

        if method == "list_project_artifacts":
            if c.memory_engine is None:
                return []
            return await c.memory_engine.list_artifact_versions(
                c.chat_id,
                artifact_key=str(args.get("key") or ""),
                limit=max(1, min(50, int(args.get("limit") or 15))),
                include_owner_only=bool(c.is_owner),
            )

        if method == "load_artifact_code":
            if c.memory_engine is None:
                return {"ok": False, "error": "MemoryEngine 3.0 не инициализирован"}
            art_row = await c.memory_engine.get_artifact_version(
                c.chat_id, args.get("key_or_id"), include_owner_only=bool(c.is_owner)
            )
            if not art_row:
                return {"ok": False, "error": f"Артефакт '{args.get('key_or_id')}' не найден"}
            return {"ok": True, **art_row}

        if method == "list_chat_sticker_packs":
            lim = max(1, min(80, int(args.get("limit") or 40)))
            scan_msgs = max(100, min(1500, int(args.get("scan_messages") or 600)))
            q_sp = str(args.get("query") or "").strip()
            if c.ref_engine is not None:
                return await c.ref_engine.discover_chat_sticker_packs(
                    c.client, c.chat_id, query=q_sp, max_packs=lim, scan_recent=scan_msgs
                )
            return []

        if method == "download_sticker_pack":
            sname = str(args.get("short_name") or "").strip()
            if not sname or c.client is None:
                return {"ok": False, "error": "Нужен short_name стикерпака"}
            lim = max(1, min(200, int(args.get("limit") or 200)))
            out_sub = re.sub(r"[^a-zA-Z0-9_-]", "_", str(args.get("out_dir") or f"pack_{sname}"))[:48]
            ws_dir = c.sandbox.workspace_for(scope_for(c), is_owner=c.is_owner) if getattr(c, "sandbox", None) else None
            if ws_dir is None:
                return {"ok": False, "error": "Sandbox workspace unavailable"}
            ws_real = ws_dir.resolve()
            dest_dir = ws_real / out_sub
            if dest_dir.is_symlink():
                return {"ok": False, "error": "Refused symlink destination directory"}
            dest_dir.mkdir(parents=False, exist_ok=True)
            if dest_dir.resolve().parent != ws_real:
                return {"ok": False, "error": "Destination escapes sandbox workspace"}
            if c.ref_engine is not None:
                cache_root = c.settings.db_path.parent / "sticker_packs"
                dl = await c.ref_engine.download_sticker_pack_cached(c.client, sname, cache_root=cache_root, limit=lim)
                if not dl.get("ok"):
                    return dl
                dir_fd = os.open(str(dest_dir), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
                items_ws: list[dict[str, Any]] = []
                try:
                    for st in (dl.get("stickers") or []):
                        src_p = Path(str(st["abs_path"]))
                        rel_fn = str(st["filename"])
                        if not src_p.is_file() or (dest_dir / rel_fn).is_symlink():
                            continue
                        try:
                            st_e = os.stat(rel_fn, dir_fd=dir_fd, follow_symlinks=False)
                            exists_ok = st_e.st_size > 0
                        except FileNotFoundError:
                            exists_ok = False
                        if not exists_ok:
                            fd_w = os.open(rel_fn, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o644, dir_fd=dir_fd)
                            try:
                                os.write(fd_w, src_p.read_bytes())
                            finally:
                                os.close(fd_w)
                        items_ws.append({
                            "index": int(st["index"]),
                            "doc_id": int(st["doc_id"]),
                            "emoji": st.get("emoji", ""),
                            "mime": st.get("mime", ""),
                            "path": f"/workspace/{out_sub}/{rel_fn}",
                        })
                finally:
                    os.close(dir_fd)
                return {
                    "ok": True,
                    "short_name": dl["short_name"],
                    "title": dl["title"],
                    "total_in_pack": dl["total_in_pack"],
                    "downloaded": len(items_ws),
                    "dir": f"/workspace/{out_sub}",
                    "stickers": items_ws,
                }
            return {"ok": False, "error": "RefEngine unavailable"}

        if method == "send_voice":
            receipt = {}
            out_sv = await self._do_send_voice(
                str(args.get("text") or ""),
                str(args.get("voice_id") or ""),
                style=str(args.get("style") or ""),
                scene=str(args.get("scene") or ""),
                pace=str(args.get("pace") or ""),
                accent=str(args.get("accent") or ""),
                speakers=args.get("speakers") if isinstance(args.get("speakers"), list) else None,
                receipt=receipt,
            )
            return _voice_result(out_sv, receipt)

        if method == "send_sticker":
            return {"result": await self._send_sticker_by_id(
                int(args.get("doc_id") or 0),
                query=str(args.get("query") or ""),
                emoji=str(args.get("emoji") or ""),
                pack=str(args.get("pack") or ""),
                kind=str(args.get("kind") or "sticker"),
                live_search=bool(args.get("live_search", False)),
                caption=str(args.get("caption") or ""),
            )}

        if method == "send_sticker_file":
            if not c.chat.get("allow_stickers", 1):
                raise RuntimeError("Стикеры выключены в этом чате")
            fp, data = self._read_ws_file(str(args.get("path") or ""), max_bytes=2_000_000)
            if fp.suffix.lower() != ".webp" and not (len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"):
                raise ValueError("Стикер должен быть в формате .webp (512x512). Используй make_sticker_webp().")
            if not c.chat.get("allow_nsfw", 0):
                await self._assert_media_safe(data, mime="image/webp", label=f"sticker:{fp.name}")
            self._consume_media_send()
            pack_doc = None
            pack_url = ""
            if not c.project_runtime and c.sticker_pack is not None and not c.chat.get("allow_nsfw", 0):
                try:
                    pres = await c.sticker_pack.add_sticker(
                        c.client, data, emoji="😎", description=f"Стикер из python_repl ({fp.name})", convert_die_cut=False
                    )
                    pack_doc = pres.get("input_doc")
                    pack_url = pres.get("pack_url") or ""
                except Exception as pe:
                    log.debug("Auto-add repl sticker to pack skipped: %s", pe)
            if pack_doc is not None:
                sent_id = await c.sender.send_file_safe(
                    c.client, c.chat_id, pack_doc, reply_to=c.delivery_reply, action="typing", thread_id=c.delivery_topic,
                )
            else:
                bio = io.BytesIO(data)
                bio.name = "sticker.webp"
                attrs = [
                    DocumentAttributeSticker(alt="😎", stickerset=InputStickerSetEmpty()),
                    DocumentAttributeFilename(file_name="sticker.webp"),
                ]
                sent_id = await c.sender.send_file_safe(
                    c.client, c.chat_id, bio, reply_to=c.delivery_reply, action="typing", attributes=attrs, thread_id=c.delivery_topic,
                )
            await self._record_bot_media(sent_id, "sticker", f"Стикер из python_repl ({fp.name})")
            c.sent_media_in_turn = True
            return {"ok": True, "sent_msg_id": sent_id, "pack_url": pack_url}

        if method == "react":
            _r_rem = bool(args.get("remove", False))
            _r_em = "" if _r_rem else str(args.get("emoji") or "👍")
            _r_out = await self._do_react(int(args.get("msg_id") or c.msg_id), _r_em, remove=_r_rem)
            return {"ok": not str(_r_out).startswith(("Ошибка", "ОТКАЗ")), "result": _r_out}

        if method == "delete_my_message":
            mids = args.get("msg_ids") if isinstance(args.get("msg_ids"), list) else None
            out_del = await self._do_delete_my_messages(
                mids, int(args.get("last_n") or 1), str(args.get("query") or ""),
                move_to_topic=int(args.get("move_to_topic") or 0),
            )
            ok_del = "Удалил свои сообщения:" in str(out_del or "")
            return {"ok": ok_del, "result": out_del}

        if method == "send_quote":
            txt = str(args.get("text") or "").strip()[:3800]
            if not txt:
                raise ValueError("Пустой текст сообщения")
            self._consume_media_send()
            from ..turn_context import resolve
            rt = int(args.get("reply_to") or c.delivery_reply or c.delivery_topic or 0)
            where = await resolve(c.client, c.chat_id, reply=rt) if args.get("reply_to") else None
            quote_topic = where.topic if where else c.delivery_topic
            qt = str(args.get("quote_text") or "").strip()[:240]
            payload = f"[quote #{rt}: {qt}] {txt}" if qt else txt
            tgt_row = await c.db.get_message_by_id(c.chat_id, rt)
            ql = {rt: (tgt_row.get("text") or "")} if tgt_row else {}
            partial_err: Optional[Exception] = None
            try:
                receipts = await c.sender.send_burst(
                    c.client, c.chat_id, payload, reply_to=rt, burst_enabled=("||" in txt), max_burst=2,
                    quote_lookup=ql, chat_username=str(c.chat.get("username") or ""), auto_collapse=True,
                    allow_tg_links=bool(c.chat.get("allow_tg_links", 1)),
                    thread_id=quote_topic,
                    return_receipts=True,
                )
            except PartialSendError as pse:
                receipts = list(pse.receipts or [])
                partial_err = pse.cause
            norm_rc = [
                rc if isinstance(rc, dict) else {"msg_id": int(rc), "text": txt, "reply_to": rt}
                for rc in (receipts or [])
            ]
            sent_ids = [int(rc["msg_id"]) for rc in norm_rc if rc.get("msg_id")]
            delivered_texts: list[str] = []
            for rc in norm_rc:
                rc_txt = strip_quote_tags(str(rc.get("text") or ""))
                if rc_txt:
                    delivered_texts.append(rc_txt)
                await self._record_bot_media(int(rc["msg_id"]), "", "", caption=rc_txt, reply_to=rc.get("reply_to"), topic=quote_topic)
            if sent_ids:
                c.sent_media_in_turn = True
                c.replied_in_turn = True
                if rt == c.msg_id:
                    c.replied_to_trigger_in_turn = True
                else:
                    c.replied_to_other_in_turn = True
                c.sent_texts_in_turn.append(" ".join(delivered_texts) if delivered_texts else strip_quote_tags(txt))
            if partial_err is not None:
                return {
                    "ok": False,
                    "partial": True,
                    "sent_msg_ids": sent_ids,
                    "error": (
                        f"Частичная доставка: {len(sent_ids)} ч. сообщения УЖЕ отправлено (#{sent_ids}) — "
                        f"({type(partial_err).__name__}: {str(partial_err)[:140]})"
                    ),
                }
            return {
                "ok": bool(sent_ids),
                "sent_msg_ids": sent_ids,
                "kind": "text",
            }

        if method == "pinterest_search":
            return await get_pinterest_client().search_pins(
                str(args.get("query") or ""), max_results=int(args.get("max_results") or 6)
            )

        if method == "pinterest_board":
            raw_b = str(args.get("board_or_url") or args.get("board") or args.get("url") or "").strip()
            if parse_board_ref(raw_b):
                return await get_pinterest_client().fetch_board(raw_b, max_results=int(args.get("max_results") or 10))
            return await get_pinterest_client().fetch_pin(raw_b)

        if method == "reply_to_message":
            return await self._do_reply_to_message(
                message_id=args.get("message_id"),
                target_user=str(args.get("target_user") or ""),
                text=str(args.get("text") or ""),
                quote_text=str(args.get("quote_text") or ""),
            )

        if method == "find_chat_references":
            q_r = str(args.get("query") or "").strip()
            snd_r = str(args.get("sender") or "").strip()
            mk_r = str(args.get("media_kind") or "all").strip().lower()
            lim_r = max(1, min(8, int(args.get("limit") or 5)))
            hits_r = await c.art.find_chat_visual_refs(
                c.client, c.chat_id, q_r, sender_hint=snd_r, media_kind=mk_r, limit=lim_r, download=False, min_prob=0.30,
                include_self_generated=bool(args.get("include_self_generated", True)),
                appearance=str(args.get("appearance") or "").strip(),
                verify_canon=bool(args.get("verify_canon", False)),
                ref_type=str(args.get("ref_type") or "any").strip().lower(),
            )
            if args.get("topic_ids"):
                thits = await self._do_chat_search(
                    query=q_r, sender=snd_r, media_filter=("photo" if mk_r == "photo" else "all"),
                    limit=20, topic_ids=args.get("topic_ids"),
                )
                seen_m = {int(h.get("msg_id") or 0) for h in hits_r if h.get("source") != "vault"}
                for th in thits:
                    if th.get("media_type") and int(th["msg_id"]) not in seen_m:
                        seen_m.add(int(th["msg_id"]))
                        hits_r.append({
                            "source": "chat_topic",
                            "msg_id": int(th["msg_id"]),
                            "kind": th["media_type"],
                            "label": f"[{th.get('topic_title') or 'раздел'}] {th.get('sender')}: {(th.get('text') or '')[:90]}",
                            "prob": 0.75,
                        })
            return hits_r[:lim_r + 4]

        if method == "chat_read_history":
            mode = str(args.get("mode") or "oldest").strip().lower()
            lim = max(1, min(1500, int(args.get("limit") or 30)))
            df = str(args.get("date_from") or "").strip()
            dt_ = str(args.get("date_to") or "").strip()
            per = str(args.get("period") or "").strip()
            after_id = int(args.get("after_id") or 0)
            before_id = int(args.get("before_id") or 0)
            snd_f = str(args.get("sender") or "").strip()
            inc_srv = bool(args.get("include_service", False))
            order = str(args.get("order") or "").strip().lower()
            rev = (mode == "oldest") or (mode == "range" and ((order == "oldest") or (bool(df) and not dt_ and order != "newest")))
            rows, _ = await self._fetch_tg_history(
                period=(per or ("recent" if not df and not dt_ else "")),
                date_from=df,
                date_to=dt_,
                limit=lim,
                offset_id=before_id,
                min_id=after_id,
                reverse=rev,
                sender=snd_f,
                parallel=(not rev and lim >= 400),
                include_service=inc_srv,
                topic_ids=args.get("topic_ids"),
            )
            return rows

        if method == "edit_my_message":
            return await edit_own_message(c, int(args.get("msg_id") or 0), str(args.get("text") or ""))

        if method == "send_poll":
            from telethon.tl.types import InputMediaPoll, Poll, PollAnswer, TextWithEntities
            q_txt = str(args.get("question") or "").strip()[:255]
            raw_opts = [str(o).strip()[:100] for o in (args.get("options") or []) if str(o).strip()]
            if not q_txt or len(raw_opts) < 2:
                raise ValueError("Для опроса нужен вопрос и минимум 2 варианта ответа")
            raw_opts = raw_opts[:10]
            self._consume_media_send()
            is_quiz = args.get("quiz_correct_index") is not None
            multi = bool(args.get("multiple_choice", False)) and not is_quiz
            anon = bool(args.get("anonymous", False))
            answers = [PollAnswer(text=TextWithEntities(opt, []), option=str(i).encode("ascii")) for i, opt in enumerate(raw_opts)]
            poll = Poll(
                id=0,
                question=TextWithEntities(q_txt, []),
                answers=answers,
                hash=0,
                public_voters=not anon,
                multiple_choice=multi,
                quiz=is_quiz,
            )
            correct = None
            if is_quiz:
                ci = int(args["quiz_correct_index"])
                if not (0 <= ci < len(raw_opts)):
                    raise ValueError(f"quiz_correct_index должен быть от 0 до {len(raw_opts) - 1}")
                correct = [ci]
            expl = str(args.get("explanation") or "").strip()[:200] or None
            media_poll = InputMediaPoll(poll=poll, correct_answers=correct, solution=expl, solution_entities=([] if expl else None))
            _rt_poll = (c.delivery_reply if c.target else None) or c.delivery_topic or c.delivery_reply
            sent_msg = await c.sender.run_action_safe(c.chat_id, lambda: send_in_topic(
                c.client.send_file, c.chat_id, media_poll, thread_id=c.delivery_topic, reply_to=_rt_poll))
            sent_id = sent_msg.id if sent_msg else None
            if sent_msg is not None and getattr(c, "db", None) is not None and hasattr(c.db, "upsert_chat_poll"):
                try:
                    from ..context_enrichment import extract_poll_snapshot
                    psnap = extract_poll_snapshot(sent_msg, int(c.chat_id), int(getattr(c, "delivery_topic", 0) or 0))
                    if psnap:
                        await c.db.upsert_chat_poll(**psnap)
                except Exception:
                    pass
            await self._record_bot_media(sent_id, "poll", f"Опрос: {q_txt} ({', '.join(raw_opts[:4])})", caption=q_txt)
            c.sent_media_in_turn = True
            return {"ok": True, "sent_msg_id": sent_id}

        if method == "send_album":
            raw_paths = [str(x) for x in (args.get("paths") or []) if str(x).strip()][:10]
            if len(raw_paths) < 2:
                raise ValueError("Для альбома нужно 2..10 файлов в /workspace (фото/видео ИЛИ однородный аудио-плейлист)")
            cap = str(args.get("caption") or "").strip()[:1000] or None
            raw_titles = args.get("titles") if isinstance(args.get("titles"), list) else []
            performer = str(args.get("performer") or "Славик").strip()[:64] or "Славик"
            bios: list[io.BytesIO] = []
            names: list[str] = []
            kinds: list[str] = []
            per_item_attrs: list[tuple[str, list]] = []
            album_group: Optional[str] = None  # "visual" | "audio"
            total_bytes = 0
            max_album_bytes = 100 * 1024 * 1024
            _audio_exts = {".mp3", ".m4a", ".ogg", ".opus", ".wav", ".flac", ".aac"}
            from telethon.tl.types import DocumentAttributeFilename
            from ..video_meme import probe_video_info

            for idx_p, rp in enumerate(raw_paths):
                fp, data = self._read_ws_file(rp, max_bytes=48 * 1024 * 1024)
                ext_low = fp.suffix.lower()
                guessed_mime = mimetypes.guess_type(fp.name)[0] or ""
                m_kind, m_mime = sniff_media_kind(data, mime_hint=guessed_mime)
                is_audio_file = (
                    ext_low in _audio_exts
                    or (m_mime or "").startswith("audio/")
                    or guessed_mime.startswith("audio/")
                )
                if is_audio_file and m_kind == "video" and ext_low in (".m4a", ".ogg", ".opus"):
                    info_probe = await probe_video_info(fp)
                    if not (info_probe.get("has_audio") and not info_probe.get("vcodec")):
                        is_audio_file = False
                item_group = "audio" if is_audio_file else ("visual" if (m_kind in ("image", "video") and m_mime != "image/gif") else "unsupported")
                if item_group == "unsupported":
                    raise ValueError(
                        f"Файл {fp.name} ({m_mime or m_kind}) нельзя поместить в медиа-альбом Telegram — отправь отдельно."
                    )
                if album_group is None:
                    album_group = item_group
                elif album_group != item_group:
                    raise ValueError(
                        f"Telegram не позволяет смешивать аудио и фото/видео в одном альбоме ({fp.name}); отправь их двумя разными альбомами."
                    )
                if item_group == "visual":
                    total_bytes += len(data)
                    if total_bytes > max_album_bytes:
                        raise ValueError(f"Суммарный размер альбома превышает {max_album_bytes // (1024 * 1024)} МБ")
                    await self._assert_media_safe(data, mime=m_mime, label=f"album:{fp.name}")
                    b = io.BytesIO(data)
                    b.name = _safe_fname(fp.name, "clip.mp4" if m_kind == "video" else "img.png")
                    bios.append(b)
                    names.append(b.name)
                    kinds.append("video" if m_kind == "video" else "photo")
                else:
                    # Inline-First Telegram Audio Playlist: auto-transcode raw WAV/FLAC/OGG -> MP3 192k
                    # so every track renders with a native inline Play button, title, performer & scrubbing.
                    track_title = (
                        str(raw_titles[idx_p]).strip()[:64]
                        if idx_p < len(raw_titles) and str(raw_titles[idx_p] or "").strip()
                        else fp.stem.replace("_", " ").strip()[:64] or f"Трек {idx_p + 1}"
                    )
                    out_bytes = data
                    out_name = _safe_fname(fp.name, f"track_{idx_p + 1:02d}.mp3")
                    out_mime = "audio/mpeg" if ext_low == ".mp3" else ("audio/mp4" if ext_low == ".m4a" else "audio/mpeg")
                    info_a = await probe_video_info(fp)
                    dur_sec = max(1, int(round(float(info_a.get("duration") or 1.0))))
                    if ext_low not in (".mp3", ".m4a"):
                        ff_bin = shutil.which("ffmpeg") or "/usr/bin/ffmpeg"
                        if Path(ff_bin).is_file():
                            with tempfile.TemporaryDirectory(prefix="slavik_albmp3_") as td_a:
                                mp3_out = Path(td_a) / f"{fp.stem}.mp3"
                                proc_a = await asyncio.create_subprocess_exec(
                                    ff_bin, "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                                    "-i", str(fp), "-vn", "-c:a", "libmp3lame", "-b:a", "192k", "-ar", "48000",
                                    "-metadata", f"title={track_title}", "-metadata", f"artist={performer}",
                                    str(mp3_out),
                                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                                )
                                try:
                                    await asyncio.wait_for(proc_a.wait(), timeout=30.0)
                                except asyncio.TimeoutError:
                                    proc_a.kill()
                                if proc_a.returncode == 0 and mp3_out.is_file() and mp3_out.stat().st_size > 200:
                                    out_bytes = mp3_out.read_bytes()
                                    out_name = _safe_fname(f"{fp.stem}.mp3", f"track_{idx_p + 1:02d}.mp3")
                                    out_mime = "audio/mpeg"
                    total_bytes += len(out_bytes)
                    if total_bytes > max_album_bytes:
                        raise ValueError(f"Суммарный размер альбома превышает {max_album_bytes // (1024 * 1024)} МБ")
                    b = io.BytesIO(out_bytes)
                    b.name = out_name
                    bios.append(b)
                    names.append(out_name)
                    kinds.append("audio")
                    per_item_attrs.append((
                        out_mime,
                        [
                            DocumentAttributeAudio(duration=dur_sec, voice=False, title=track_title, performer=performer),
                            DocumentAttributeFilename(file_name=out_name),
                        ],
                    ))

            # P1-18: Reserve outgoing media budget BEFORE Telegram upload, refunding on any failure/cancellation
            self._consume_media_send()
            inline_kind = "audio_playlist" if album_group == "audio" else "media_album"
            send_kwargs: dict[str, Any] = dict(
                caption=cap, reply_to=c.delivery_reply,
                allow_tg_links=bool(c.chat.get("allow_tg_links", 1)),
                thread_id=c.delivery_topic,
            )
            if album_group == "audio":
                send_kwargs["action"] = "audio"
                send_kwargs["per_item_attrs"] = per_item_attrs
            try:
                ids = await c.sender.send_album_safe(c.client, c.chat_id, bios, **send_kwargs)
            except TypeError:
                # Compatible with legacy/shadow stubs whose send_album_safe doesn't accept action/per_item_attrs
                send_kwargs.pop("action", None)
                send_kwargs.pop("per_item_attrs", None)
                ids = await c.sender.send_album_safe(c.client, c.chat_id, bios, **send_kwargs)
            except BaseException:
                c.media_sends_in_turn = max(0, int(c.media_sends_in_turn or 0) - 1)
                raise
            for idx_a, aid in enumerate(ids):
                m_t = kinds[idx_a] if idx_a < len(kinds) else ("audio" if album_group == "audio" else "photo")
                lbl_a = "Аудио-плейлист" if album_group == "audio" else "Альбом"
                await self._record_bot_media(
                    aid, m_t, f"{lbl_a} ({idx_a + 1}/{len(ids)}: {names[idx_a] if idx_a < len(names) else 'item'})",
                    caption=(cap or "") if idx_a == 0 else "",
                )
                if m_t == "photo" and idx_a < len(bios) and getattr(c, "db", None) is not None and hasattr(c.db, "record_chat_visual"):
                    try:
                        from ..media_gate import compute_dhash
                        raw_ab = bios[idx_a].getvalue()
                        dh_ab = await asyncio.to_thread(compute_dhash, raw_ab)
                        await c.db.record_chat_visual(
                            c.chat_id, msg_id=int(aid), thread_id=int(c.delivery_topic or c.thread_id or 0),
                            sender_id=0, is_bot=True,
                            sha256=hashlib.sha256(raw_ab).hexdigest(), dhash=dh_ab,
                        )
                    except Exception:
                        pass
            c.sent_media_in_turn = True
            if cap:
                c.sent_media_caption_in_turn = True
                c.sent_texts_in_turn.append(cap)
            return {"ok": True, "sent_msg_ids": ids, "inline_kind": inline_kind, "count": len(ids)}

        if method == "send_dice":
            from telethon.tl.types import InputMediaDice
            from ..context_enrichment import format_dice_desc, resolve_dice_emoji
            em = resolve_dice_emoji(str(args.get("emoji") or "🎲"))
            self._consume_media_send()
            _rt = c.delivery_reply or (int(c.delivery_topic) if getattr(c, "delivery_topic", 0) else None)
            sent = await c.sender.run_action_safe(c.chat_id, lambda: send_in_topic(
                c.client.send_file, c.chat_id, InputMediaDice(emoticon=em), thread_id=c.delivery_topic, reply_to=_rt))
            val = getattr(getattr(sent, "media", None), "value", None)
            sent_id = sent.id if sent else None
            desc = format_dice_desc(em, val)
            await self._record_bot_media(sent_id, "кубик", desc, caption="")
            c.sent_media_in_turn = True
            return {"ok": True, "sent_msg_id": sent_id, "emoji": em, "value": val, "result": desc}

        if method == "chat_sql":
            from .primitives import exec_chat_sql
            db_p = getattr(c.db, "path", None) if c.db is not None else None
            if not db_p or str(db_p) == ":memory:":
                return {"ok": False, "error": "Локальная файловая БД недоступна для chat_sql."}
            return await exec_chat_sql(
                Path(db_p),
                c.chat_id,
                str(args.get("sql") or ""),
                params=args.get("params") if isinstance(args.get("params"), list) else None,
                limit=int(args.get("limit") or 200),
                max_limit=2000,
            )

        if method == "live_quote":
            from .primitives import exec_live_quote
            http_c = getattr(c.llm, "_http", None) if c.llm is not None else None
            return await exec_live_quote(
                symbols=args.get("symbols") if isinstance(args.get("symbols"), list) else None,
                history_days=int(args.get("history_days") or 0),
                weather_city=str(args.get("weather_city") or ""),
                timezone_name=str(args.get("timezone") or ""),
                http_client=http_c,
            )

        if method == "chat_recent":
            lim = max(1, min(15000, int(args.get("limit") or 50)))
            off = int(args.get("offset_id") or 0)
            mid_f = int(args.get("min_id") or 0)
            rev = bool(args.get("reverse", False))
            snd = str(args.get("sender") or "").strip()
            ckey = json.dumps(["chat_recent", lim, off, mid_f, rev, snd, args.get("topic_ids")], ensure_ascii=False, sort_keys=True, default=str)
            if ckey in c.tg_history_cache:
                return [dict(r) for r in c.tg_history_cache[ckey]]
            rows, _ = await self._fetch_tg_history(
                period="recent", limit=lim, offset_id=off, min_id=mid_f, reverse=rev, sender=snd, parallel=True,
                topic_ids=args.get("topic_ids"),
            )
            if rows and len(c.tg_history_cache) < 12:
                c.tg_history_cache[ckey] = [dict(r) for r in rows]
            return rows

        if method == "chat_oldest":
            lim = max(1, min(2000, int(args.get("limit") or 30)))
            after_id = int(args.get("after_id") or args.get("min_id") or 0)
            snd = str(args.get("sender") or "").strip()
            inc_srv = bool(args.get("include_service", False))
            rows, _ = await self._fetch_tg_history(
                period="recent", limit=lim, min_id=after_id, reverse=True, sender=snd, include_service=inc_srv,
                topic_ids=args.get("topic_ids"),
            )
            return rows

        if method == "chat_history_by_date":
            per = str(args.get("period") or "").strip()
            df = str(args.get("date_from") or "").strip()
            dt_ = str(args.get("date_to") or "").strip()
            if not per and not df and not dt_:
                per = "yesterday"
            lim = max(10, min(15000, int(args.get("max_messages") or 2000)))
            off = int(args.get("offset_id") or 0)
            mid_f = int(args.get("min_id") or 0)
            rev = bool(args.get("reverse", False))
            snd = str(args.get("sender") or "").strip()
            ckey = json.dumps(["chat_history_by_date", per, df, dt_, lim, off, mid_f, rev, snd, args.get("topic_ids")], ensure_ascii=False, sort_keys=True, default=str)
            if ckey in c.tg_history_cache:
                return [dict(r) for r in c.tg_history_cache[ckey]]
            rows, _ = await self._fetch_tg_history(
                period=per, date_from=df, date_to=dt_, limit=lim,
                offset_id=off, min_id=mid_f, reverse=rev, sender=snd, parallel=True,
                topic_ids=args.get("topic_ids"),
            )
            if rows and len(c.tg_history_cache) < 12:
                c.tg_history_cache[ckey] = [dict(r) for r in rows]
            return rows

        if method == "chat_get_message":
            mid = int(args.get("msg_id") or 0)
            if not mid:
                raise ValueError("Нужен msg_id")
            m = await c.client.get_messages(c.chat_id, ids=mid)
            if not m:
                return {"found": False, "msg_id": mid}
            sid_m, sname, suname = await self._extract_tg_sender(m)
            reacts = []
            if getattr(m, "reactions", None) and getattr(m.reactions, "results", None):
                for rr in m.reactions.results[:12]:
                    reacts.append({"emoji": getattr(rr.reaction, "emoticon", None) or "custom", "count": int(rr.count or 0)})
            return {
                "found": True,
                "msg_id": int(m.id),
                "date": m.date.isoformat() if m.date else "",
                "sender_id": sid_m,
                "sender_name": sname[:64],
                "username": suname,
                "topic_id": self._msg_topic_id(m),
                "text": (m.raw_text or "")[:3000],
                "reply_to_msg_id": real_reply_to_msg_id(m),
                "quote_text": (getattr(m.reply_to, "quote_text", None) or "") if m.reply_to else "",
                "forwarded": bool(getattr(m, "fwd_from", None)),
                "has_media": bool(m.media),
                "media_kind": ("photo" if m.photo else ("voice" if m.voice else ("sticker" if m.sticker else ("video" if m.video else (type(m.media).__name__ if m.media else ""))))),
                "reactions": reacts,
            }

        if method == "chat_pinned":
            from telethon.tl.types import InputMessagesFilterPinned
            lim = max(1, min(15, int(args.get("limit") or 10)))
            msgs = await c.client.get_messages(c.chat_id, limit=lim, filter=InputMessagesFilterPinned())
            res_p = []
            for m in (msgs or []):
                if not m:
                    continue
                res_p.append({
                    "msg_id": int(m.id),
                    "date": m.date.isoformat() if m.date else "",
                    "sender_id": int(m.sender_id or 0),
                    "text": (m.raw_text or "")[:1200],
                    "has_media": bool(m.media),
                })
            return res_p

        if method == "chat_info":
            ent = await c.client.get_entity(c.chat_id)
            about = ""
            p_cnt = getattr(ent, "participants_count", None)
            try:
                from telethon.tl.functions.channels import GetFullChannelRequest
                from telethon.tl.types import Channel
                if isinstance(ent, Channel):
                    full = await c.client(GetFullChannelRequest(ent))
                    about = (getattr(full.full_chat, "about", "") or "")[:600]
                    p_cnt = getattr(full.full_chat, "participants_count", p_cnt)
            except Exception:
                pass
            return {
                "chat_id": int(c.chat_id),
                "title": getattr(ent, "title", None) or c.chat.get("title") or "",
                "username": getattr(ent, "username", "") or "",
                "about": about,
                "participants_count": p_cnt,
                "rights": {
                    "allow_art": bool(c.chat.get("allow_art", 1)),
                    "allow_voice": bool(c.chat.get("allow_voice", 1)),
                    "allow_stickers": bool(c.chat.get("allow_stickers", 1)),
                    "allow_reactions": bool(c.chat.get("allow_reactions", 1)),
                    "allow_proactive": bool(c.chat.get("allow_proactive", 0)),
                    "allow_tg_links": bool(c.chat.get("allow_tg_links", 1)),
                },
                "limits": {
                    "user_daily_msg_limit": int(c.chat.get("user_daily_msg_limit") or 10),
                    "user_daily_art_limit": int(c.chat.get("user_daily_art_limit") or 2),
                    "daily_msg_limit": int(c.chat.get("daily_msg_limit") or 50),
                    "daily_art_limit": int(c.chat.get("daily_art_limit") or 10),
                },
            }

        if method == "chat_members":
            return await self._do_chat_members(
                query=str(args.get("query") or ""),
                limit=int(args.get("limit") or 50),
                admins_only=bool(args.get("admins_only", False)),
            )

        if method == "chat_admins":
            return await self._do_chat_members(limit=int(args.get("limit") or 50), admins_only=True)

        if method == "get_user_info":
            uid, dname, uname = await self._resolve_user(args.get("target", "sender"))
            bio = ""
            is_premium = False
            is_bot = False
            has_avatar = False
            status_name = ""
            try:
                from telethon.tl.functions.users import GetFullUserRequest
                fu = await c.client(GetFullUserRequest(uid))
                bio = (getattr(fu.full_user, "about", "") or "")[:400]
                u_obj = next((u for u in (getattr(fu, "users", None) or []) if int(u.id) == uid), None)
                if u_obj:
                    is_premium = bool(getattr(u_obj, "premium", False))
                    is_bot = bool(getattr(u_obj, "bot", False))
                    has_avatar = bool(getattr(u_obj, "photo", None))
                    st = getattr(u_obj, "status", None)
                    status_name = type(st).__name__.replace("UserStatus", "").lower() if st else ""
                    fn = f"{getattr(u_obj, 'first_name', '') or ''} {getattr(u_obj, 'last_name', '') or ''}".strip()
                    if fn:
                        dname = fn
                    if getattr(u_obj, "username", None):
                        uname = u_obj.username
            except Exception:
                pass
            facts_u = [r["statement"] for r in await c.memory_engine.get_active_facts_for_user(c.chat_id, uid, limit=12)] if c.memory_engine else []
            port_u = await c.memory_engine.get_user_portrait(c.chat_id, uid) if c.memory_engine else None
            sub = await c.db.get_subscription(c.chat_id, uid) or {}
            return {
                "user_id": uid,
                "display_name": dname,
                "username": uname,
                "bio": bio,
                "is_premium": is_premium,
                "is_bot": is_bot,
                "has_avatar": has_avatar,
                "status": status_name,
                "facts": facts_u,
                "portrait": (port_u.get("portrait") if port_u else ""),
                "respect": int(port_u.get("respect") or 0) if port_u else 0,
                "trust": int(port_u.get("trust") or 0) if port_u else 0,
                "friction": int(port_u.get("friction") or 0) if port_u else 0,
                "tier": sub.get("tier", "free"),
            }

        if method == "download_gallery":
            from ..web_fetcher import download_gallery_items

            self._consume_rpc_budget("web", non_owner_max=8, owner_max=16)
            g_url = str(args.get("url") or "").strip()
            if not g_url.startswith(("http://", "https://")):
                raise ValueError("Укажи корректный http/https URL галереи или поста")
            allow_nsfw_g = bool(c.chat.get("allow_nsfw", 0))
            bad_g, reason_g = is_hard_banned_web_query_or_url(g_url) if allow_nsfw_g else is_unsafe_web_query_or_url(g_url)
            if bad_g:
                raise PermissionError(f"ОТКАЗ_ФИЛЬТРА: URL заблокирован фильтром безопасности ({reason_g}).")
            max_items_g = max(1, min(20, int(args.get("max_items") or 10)))
            out_dir_raw = str(args.get("out_dir") or "/workspace/gallery").strip() or "/workspace/gallery"
            dl_g = await download_gallery_items(g_url, max_items=max_items_g, max_bytes_per_file=48 * 1024 * 1024)
            if not dl_g.get("ok"):
                return dl_g
            td_g: Path = dl_g["temp_dir"]
            saved_paths: list[str] = []
            skipped_safety = 0
            try:
                ws_root = self._ws_root()
                rel_dir = out_dir_raw.removeprefix("/workspace/").removeprefix("/workspace").strip("/") or "gallery"
                target_dir = c.sandbox.resolve_workspace_path(scope_for(c), rel_dir, is_owner=c.is_owner, for_write=True)
                target_dir.mkdir(parents=True, exist_ok=True)
                for idx_f, src_f in enumerate(dl_g["files"], 1):
                    raw_f = await asyncio.to_thread(src_f.read_bytes)
                    if self._sniff_img_bytes(raw_f)[0]:
                        try:
                            await self._assert_media_safe(raw_f, mime=mimetypes.guess_type(src_f.name)[0] or "", label=f"gallery:{src_f.name}")
                        except Exception:
                            skipped_safety += 1
                            continue
                    safe_n = _safe_fname(f"{idx_f:02d}_{src_f.name}", f"item_{idx_f:02d}{src_f.suffix.lower() or '.bin'}")
                    dest_f = (target_dir / safe_n).resolve()
                    if not dest_f.is_relative_to(ws_root.resolve()):
                        continue
                    safe_write_workspace(dest_f, raw_f, root=ws_root)
                    saved_paths.append(f"/workspace/{dest_f.relative_to(ws_root.resolve()).as_posix()}")
            finally:
                shutil.rmtree(td_g, ignore_errors=True)
            return {
                "ok": bool(saved_paths),
                "paths": saved_paths,
                "count": len(saved_paths),
                "skipped_safety": skipped_safety,
                "backend": dl_g.get("backend", "gallery-dl"),
                "ready_for_send_album": 2 <= len(saved_paths) <= 10,
                **({k: dl_g[k] for k in ("author", "author_url", "work_url", "title") if dl_g.get(k)}),
            }

        if method in ("fetch_file", "download_file"):
            from ..web_fetcher import (
                curl_cffi_get,
                download_gallery_items,
                extract_direct_download_candidates,
                is_gallery_platform_url,
                is_media_platform_url,
                resolve_cloud_api_url,
                rewrite_direct_download_url,
            )

            self._consume_rpc_budget("web", non_owner_max=12, owner_max=24)
            url = str(args.get("url") or "").strip()
            if not url.startswith(("http://", "https://")):
                raise ValueError("Укажи корректный http/https URL файла")
            allow_nsfw_f = bool(c.chat.get("allow_nsfw", 0))
            bad_u, reason_u = is_hard_banned_web_query_or_url(url) if allow_nsfw_f else is_unsafe_web_query_or_url(url)
            if bad_u:
                raise PermissionError(f"ОТКАЗ_ФИЛЬТРА: URL заблокирован фильтром безопасности ({reason_u}).")
            req_hdrs: dict[str, str] = {}
            ref_s = str(args.get("referer") or "").strip()
            if ref_s.startswith(("http://", "https://")):
                req_hdrs["Referer"] = ref_s[:400]
            raw_fn_arg = str(args.get("filename") or "").strip()
            pref_ext = Path(raw_fn_arg).suffix.lower() if raw_fn_arg else ""
            max_b = 48 * 1024 * 1024

            # Stage 0: Deterministic public file-host URL normalization + official cloud/repo/archive APIs
            eff_url, _rw_rule = rewrite_direct_download_url(url, preferred_ext=pref_ext)
            cloud_fname = ""
            cloud_res = await resolve_cloud_api_url(eff_url, max_bytes=max_b, preferred_ext=pref_ext, get_fn=safe_get)
            if cloud_res:
                eff_url, cloud_fname, _ = cloud_res

            # Stage 1: Direct SSRF-pinned HTTP GET (with domain-aware UA + polite retry)
            ir = await safe_get(
                eff_url,
                max_bytes=max_b,
                timeout=45.0,
                max_redirects=6,
                headers=(req_hdrs or None),
            )
            # Stage 1b: Fast curl_cffi Chrome TLS/JA3/HTTP2 fallback on 401/403/406/429/451/503
            if ir.status_code in (401, 403, 406, 429, 451, 503):
                try:
                    ir_cf = await curl_cffi_get(
                        eff_url,
                        max_bytes=max_b,
                        timeout=35.0,
                        max_redirects=6,
                        headers=(req_hdrs or None),
                    )
                    if ir_cf is not None and (ir_cf.is_success or ir_cf.status_code < ir.status_code):
                        ir = ir_cf
                except Exception:
                    pass
            # Stage 1c: Transparent Camofox browser fallback when still blocked by JS/cookie gates
            if ir.status_code in (401, 403, 406, 429, 451, 503) and getattr(c, "browser_enabled", False):
                try:
                    from .browser import fetch_bytes_via_browser

                    b_res = await fetch_bytes_via_browser(self, eff_url)
                    if b_res and b_res[1]:
                        from ..netguard import SafeResponse as _SR
                        b_name, b_raw, b_mime = b_res
                        ir = _SR(
                            url=eff_url,
                            status_code=200,
                            headers={
                                "content-type": b_mime or mimetypes.guess_type(b_name)[0] or "application/octet-stream",
                                **({"content-disposition": f'attachment; filename="{b_name}"'} if b_name else {}),
                            },
                            content=b_raw,
                            truncated=False,
                        )
                except Exception:
                    pass
            ir.raise_for_status()
            if ir.truncated:
                raise RuntimeError("Файл превышает лимит 48 МБ (потолок загрузки Telegram)")
            ctype = (ir.content_type or "").split(";", 1)[0].strip().lower()
            final_url = str(getattr(ir, "url", "") or eff_url)
            url_name = Path(urllib.parse.unquote(urllib.parse.urlsplit(final_url).path)).name
            wants_html = (
                bool(args.get("allow_html", False))
                or raw_fn_arg.lower().endswith((".html", ".htm"))
                or url_name.lower().endswith((".html", ".htm"))
            )
            # Stage 2, 3 & 4: Smart HTML-wrapper extraction (MediaFire/HTML5/direct links -> yt-dlp -> gallery-dl)
            if ctype in ("text/html", "application/xhtml+xml") and not wants_html:
                cands_html = extract_direct_download_candidates(ir.text(), final_url, preferred_ext=pref_ext)
                resolved_ok = False
                for cand in cands_html[:3]:
                    cu = cand["url"]
                    bad_c, _ = is_hard_banned_web_query_or_url(cu) if allow_nsfw_f else is_unsafe_web_query_or_url(cu)
                    if bad_c:
                        continue
                    if cand["kind"] == "hls_stream":
                        dl_hls = await download_external_media(
                            cu, cache_dir=c.settings.cache_dir, audio_only=(pref_ext in AUDIO_EXTS)
                        )
                        if dl_hls.get("ok") and dl_hls.get("path"):
                            cfp = Path(dl_hls["path"])
                            ext_h = cfp.suffix.lower() or ".mp4"
                            fname_h = _safe_fname(raw_fn_arg, f"stream_{uuid.uuid4().hex[:8]}{ext_h}")
                            if not Path(fname_h).suffix:
                                fname_h += ext_h
                            dest_h = c.sandbox.resolve_workspace_path(scope_for(c), fname_h, is_owner=c.is_owner, for_write=True)
                            safe_write_workspace(dest_h, await asyncio.to_thread(cfp.read_bytes), root=self._ws_root())
                            return f"/workspace/{dest_h.name}"
                        continue
                    try:
                        ir2 = await safe_get(
                            cu,
                            max_bytes=max_b,
                            timeout=45.0,
                            max_redirects=6,
                            headers={"Referer": final_url},
                        )
                        if ir2.status_code in (401, 403, 406, 429, 503):
                            ir2_cf = await curl_cffi_get(cu, max_bytes=max_b, timeout=35.0, headers={"Referer": final_url})
                            if ir2_cf is not None and ir2_cf.is_success:
                                ir2 = ir2_cf
                        ct2 = (ir2.content_type or "").split(";", 1)[0].strip().lower()
                        if ir2.is_success and not ir2.truncated and len(ir2.content) > 128 and ct2 not in ("text/html", "application/xhtml+xml"):
                            ir = ir2
                            ctype = ct2
                            final_url = str(getattr(ir2, "url", "") or cu)
                            url_name = Path(urllib.parse.unquote(urllib.parse.urlsplit(final_url).path)).name
                            resolved_ok = True
                            break
                    except Exception:
                        continue

                if not resolved_ok and is_media_platform_url(final_url):
                    dl_m = await download_external_media(
                        final_url, cache_dir=c.settings.cache_dir, audio_only=(pref_ext in AUDIO_EXTS)
                    )
                    if dl_m.get("ok") and dl_m.get("path"):
                        cfp = Path(dl_m["path"])
                        ext_m = cfp.suffix.lower() or ".bin"
                        fname_m = _safe_fname(raw_fn_arg, f"{dl_m.get('platform', 'media')}_{uuid.uuid4().hex[:8]}{ext_m}")
                        if not Path(fname_m).suffix:
                            fname_m += ext_m
                        dest_m = c.sandbox.resolve_workspace_path(scope_for(c), fname_m, is_owner=c.is_owner, for_write=True)
                        safe_write_workspace(dest_m, await asyncio.to_thread(cfp.read_bytes), root=self._ws_root())
                        return f"/workspace/{dest_m.name}"

                if not resolved_ok and is_gallery_platform_url(final_url):
                    dl_g1 = await download_gallery_items(final_url, max_items=1, max_bytes_per_file=max_b)
                    if dl_g1.get("ok") and dl_g1.get("files"):
                        td_g1: Path = dl_g1["temp_dir"]
                        try:
                            src_g1 = dl_g1["files"][0]
                            raw_g1 = await asyncio.to_thread(src_g1.read_bytes)
                            if not allow_nsfw_f and self._sniff_img_bytes(raw_g1)[0]:
                                await self._assert_media_safe(raw_g1, mime=mimetypes.guess_type(src_g1.name)[0] or "", label=f"fetch_gallery:{src_g1.name}")
                            ext_g1 = src_g1.suffix.lower() or ".bin"
                            fname_g1 = _safe_fname(raw_fn_arg, src_g1.name)
                            if raw_fn_arg and not Path(fname_g1).suffix:
                                fname_g1 += ext_g1
                            dest_g1 = c.sandbox.resolve_workspace_path(scope_for(c), fname_g1, is_owner=c.is_owner, for_write=True)
                            safe_write_workspace(dest_g1, raw_g1, root=self._ws_root())
                            return f"/workspace/{dest_g1.name}"
                        finally:
                            shutil.rmtree(td_g1, ignore_errors=True)

                if not resolved_ok:
                    raise RuntimeError(
                        f"По ссылке вернулась HTML-страница ({ctype or 'text/html'}, {len(ir.content)} байт, "
                        f"final_url={final_url[:140]}), а не бинарный файл."
                    )
            cd_hdr = str((ir.headers or {}).get("content-disposition") or "")
            cd_name = ""
            if cd_hdr:
                m_utf8 = re.search(r"filename\*\s*=\s*(?:utf-8''|UTF-8'')([^;\r\n]+)", cd_hdr)
                if m_utf8:
                    cd_name = urllib.parse.unquote(m_utf8.group(1).strip().strip("\"'"))
                else:
                    m_plain = re.search(r'filename\s*=\s*"([^"]+)"|filename\s*=\s*([^;\r\n]+)', cd_hdr)
                    if m_plain:
                        cd_name = (m_plain.group(1) or m_plain.group(2) or "").strip().strip("\"'")
            if self._sniff_img_bytes(ir.content)[0]:
                await self._assert_media_safe(ir.content, mime=ctype, label=f"fetch:{url[:70]}")
            mime_ext_map = {
                "image/jpeg": ".jpg",
                "audio/mpeg": ".mp3",
                "audio/mp4": ".m4a",
                "audio/ogg": ".ogg",
                "application/ogg": ".ogg",
                "application/pdf": ".pdf",
                "application/zip": ".zip",
                "application/vnd.android.package-archive": ".apk",
            }
            ext = mime_ext_map.get(ctype) or mimetypes.guess_extension(ctype) or ".bin"
            if ext in (".jpe", ".jpeg"):
                ext = ".jpg"
            inferred = cd_name or cloud_fname or (url_name if "." in url_name and len(url_name) <= 120 else "")
            fallback_name = _safe_fname(inferred, f"web_{uuid.uuid4().hex[:8]}{ext}")
            if not Path(fallback_name).suffix:
                fallback_name += ext
            fname = _safe_fname(raw_fn_arg, fallback_name)
            if raw_fn_arg and not Path(fname).suffix:
                fname += Path(fallback_name).suffix or ext
            dest = c.sandbox.resolve_workspace_path(scope_for(c), fname, is_owner=c.is_owner, for_write=True)
            safe_write_workspace(dest, ir.content, root=self._ws_root())
            return f"/workspace/{dest.name}"

        if method in ("media_index", "media_status", "media_find", "media_clip"):
            sm = getattr(c, "stream_moments", None)
            if sm is None:
                raise RuntimeError("нарезатор моментов недоступен")
            aud_mdl = c.chat.get("audio_model_override") or c.settings.default_audio_model
            if method == "media_index":
                self._consume_rpc_budget("media_index", non_owner_max=3, owner_max=8)
                running = sum(1 for t in sm._tasks.values() if not t.done())
                if running >= 2:
                    raise RuntimeError("уже идут 2 индексации, дождись их (media_status)")
                raw_src = str(args.get("source") or "").strip()
                if raw_src and not raw_src.lstrip("#").isdigit():
                    allow_nsfw_m = bool(c.chat.get("allow_nsfw", 0))
                    bad_m, reason_m = (
                        is_hard_banned_web_query_or_url(raw_src)
                        if allow_nsfw_m
                        else is_unsafe_web_query_or_url(raw_src)
                    )
                    if bad_m:
                        raise PermissionError(f"ОТКАЗ_ФИЛЬТРА: URL заблокирован фильтром безопасности ({reason_m}).")
                    await assert_public_url(raw_src)
                return await sm.start_index(
                    raw_src,
                    chat_id=c.chat_id,
                    client=c.client,
                    max_duration_sec=(MAX_DURATION_SEC if c.is_owner else NON_OWNER_MAX_DURATION_SEC),
                    audio_model=aud_mdl,
                )
            key = str(args.get("source_key") or "").strip()
            if method == "media_status":
                st = await sm.status(key, chat_id=c.chat_id)
                return {k: st.get(k) for k in ("ok", "error", "status", "title", "duration", "chunks_done", "chunks_total", "running")}
            if method == "media_find":
                self._consume_rpc_budget("media_find", non_owner_max=4, owner_max=15)
                return await sm.find(
                    key, str(args.get("query") or ""), top=int(args.get("top") or 3),
                    chat_id=c.chat_id, audio_model=aud_mdl,
                )
            self._consume_rpc_budget("media_clip", non_owner_max=6, owner_max=16)
            fname = _safe_fname(args.get("filename"), f"clip_{uuid.uuid4().hex[:6]}.mp4")
            if not fname.endswith(".mp4"):
                fname += ".mp4"
            dest = c.sandbox.resolve_workspace_path(scope_for(c), fname, is_owner=c.is_owner, for_write=True)
            ws_root = self._ws_root()
            res = await sm.clip(
                key, float(args.get("start") or 0), float(args.get("end") or 0), dest,
                chat_id=c.chat_id, client=c.client,
                write_fn=lambda raw: safe_write_workspace(dest, raw, root=ws_root),
            )
            if res.get("ok"):
                res["path"] = f"/workspace/{dest.name}"
            return res

        if method == "transcribe_audio":
            tgt = args.get("target")
            if isinstance(tgt, int) or (isinstance(tgt, str) and tgt.strip().lstrip("#").isdigit()):
                mid = int(str(tgt).strip().lstrip("#"))
                m = await c.client.get_messages(c.chat_id, ids=mid)
                if not m or not m.media:
                    raise ValueError(f"В сообщении #{mid} нет аудио/голосового")
                raw = await self._download_msg_media(m, max_bytes=8 * 1024 * 1024)
                mime = getattr(getattr(m, "file", None), "mime_type", None) or "audio/ogg"
            else:
                fp, raw = self._read_ws_file(str(tgt or ""), max_bytes=8 * 1024 * 1024)
                mime = mimetypes.guess_type(fp.name)[0] or "audio/ogg"
            aud_mdl = c.chat.get("audio_model_override") or c.settings.default_audio_model
            return await c.llm.transcribe_audio(raw, mime_type=mime, model=aud_mdl)

        if method == "list_stickers":
            q = str(args.get("query") or "").strip().lower()
            lim = max(1, min(40, int(args.get("limit") or 25)))
            all_st = await c.db.list_stickers(approved_only=True)
            if q:
                all_st = [
                    s for s in all_st
                    if q in f"{s.get('alt_emoji','')} {s.get('description','')} {s.get('mood_tags','')} {s.get('pack_short','')} {s.get('pack_title','')}".lower()
                ]
            return [
                {"doc_id": int(s["doc_id"]), "emoji": s.get("alt_emoji", ""), "desc": s.get("description", ""), "mood": s.get("mood_tags", ""), "pack": s.get("pack_short", "")}
                for s in all_st[:lim]
            ]

        if method == "search_palace":
            q = str(args.get("query") or "").strip()
            lim = max(1, min(30, int(args.get("limit") or 10)))
            if c.memory_engine is None:
                return []
            s1 = await c.memory_engine.recall_system1(chat_id=c.chat_id, query=q or "память", sender_id=c.sender_id, thread_id=c.thread_id)
            return [{"id": x["id"], "family": x["family"], "kind": x["kind"], "statement": x["statement"]} for x in s1.facts_situations[:lim]]

        if method == "save_palace":
            hall = str(args.get("hall") or "facts").strip().lower()
            quote = str(args.get("quote") or "").strip()[:400]
            if not quote or c.memory_engine is None:
                raise ValueError("Пустой текст для памяти")
            from ..memory_engine import AuthorityTier
            fam = "culture" if hall == "memes" else ("situation" if hall == "events" else "atomic")
            kind = "open_loop" if hall == "open_loops" else ("meme" if hall == "memes" else hall)
            kws = [x.strip() for x in str(args.get("keywords") or "").split() if len(x.strip()) >= 2][:8]
            sal = max(1, min(10, int(args.get("salience") or 6)))
            res_p = await c.memory_engine.upsert_memory_item(
                chat_id=c.chat_id, family=fam, kind=kind, statement=quote, associative_cues=kws,
                title=(quote[:64] if fam == "situation" else ""),
                salience=sal, provenance="self_asserted" if c.is_owner else "peer_report",
                authority_tier=int(AuthorityTier.ADMIN_POLICY if c.is_owner else AuthorityTier.PEER_ASSERTION),
                source_msg_id=int(c.msg_id or 0),
                share_scope=("local" if kind == "open_loop" else "federated"),
            )
            return {"ok": bool(res_p.get("ok")), "id": res_p.get("id"), "family": fam, "kind": kind}

        if method == "schedule_followup":
            return await self._do_schedule_followup(
                about=str(args.get("about") or ""),
                when=str(args.get("when") or ""),
                delay_minutes=int(args.get("delay_minutes") or 0),
                target_user=str(args.get("target_user") or ""),
            )

        if method == "hybrid_search":
            if c.vec_mem is None:
                raise RuntimeError("Гибридный индекс памяти ещё не инициализирован")
            q = str(args.get("query") or "").strip()
            raw_k = args.get("kinds")
            kinds = [str(k) for k in raw_k] if isinstance(raw_k, list) and raw_k else None
            lim = max(1, min(20, int(args.get("limit") or 10)))
            sel_t, _ = await self._resolve_topic_ids(args.get("topic_ids"))
            if sel_t is None:
                eff_tid = c.thread_id or None
            elif len(sel_t) == 0:
                eff_tid = None
            elif len(sel_t) == 1:
                eff_tid = sel_t[0]
            else:
                sub = await asyncio.gather(
                    *(c.vec_mem.hybrid_search(c.chat_id, q, kinds=kinds, thread_id=ts_, limit=max(4, lim // len(sel_t) + 2)) for ts_ in sel_t[:5]),
                    return_exceptions=True,
                )
                merged_h, seen_k = [], set()
                for sr in sub:
                    if isinstance(sr, dict):
                        for hh in (sr.get("hits") or []):
                            hk = (str(hh.get("kind") or ""), int(hh.get("ref_id") or 0))
                            if hk not in seen_k:
                                seen_k.add(hk)
                                merged_h.append(hh)
                merged_h.sort(
                    key=lambda x: (
                        float(x["decision_p"]) if x.get("decision_p") is not None else -1.0,
                        float(x.get("cosine") or 0.0),
                    ),
                    reverse=True,
                )
                return {"hits": merged_h[:lim], "meta": {"multi_topic": True, "topics": sel_t[:5]}}
            return await c.vec_mem.hybrid_search(
                c.chat_id, q, kinds=kinds, thread_id=eff_tid, limit=lim
            )

        if method == "web_digest_link":
            self._consume_rpc_budget("web", non_owner_max=12, owner_max=24)
            aux_mdl = c.chat.get("aux_model_override") or await c.db.get_setting("aux_model", c.settings.default_aux_model)
            return await digest_link(
                c.llm,
                str(args.get("url") or ""),
                focus=str(args.get("focus") or ""),
                aux_model=aux_mdl,
                tavily_api_key=c.settings.tavily_api_key,
            )

        if method == "get_tool_result":
            rk = str(args.get("ref_key") or "").strip()
            if rk not in c.tool_results:
                avail = ", ".join(sorted(c.tool_results.keys())) or "пусто"
                raise KeyError(f"Хэндл '{rk}' не найден (доступны: {avail})")
            return c.tool_results[rk]

        if method == "propose_skill":
            if c.skills_forge is None:
                raise RuntimeError("SkillsForge не инициализирован")
            return await c.skills_forge.create_draft(
                slug=str(args.get("slug") or ""),
                title=str(args.get("title") or ""),
                description=str(args.get("description") or ""),
                code_recipe=str(args.get("code_recipe") or ""),
                source_chat_id=c.chat_id,
                proposed_by=c.sender_id,
            )

        if method == "video_to_meme":
            return await self._do_video_to_meme(
                message_id=int(args.get("message_id") or 0),
                output_format=str(args.get("output_format") or "gif"),
                subtitle_text=("auto" if args.get("subtitle_text") is None else str(args.get("subtitle_text"))),
                top_text=str(args.get("top_text") or ""),
                start_sec=float(args.get("start_sec") or 0.0),
                duration_sec=float(args.get("duration_sec") or 0.0),
                add_to_pack=bool(args.get("add_to_pack", True)),
                emoji=str(args.get("emoji") or "😂"),
                circle_mask=(None if args.get("circle_mask") is None else bool(args.get("circle_mask"))),
                caption=str(args.get("caption") or ""),
            )

        if method == "manage_self_settings":
            # Security boundary: privileged owner settings/blacklist changes are NEVER callable from sandbox code!
            raise PermissionError("ОТКАЗ: manage_self_settings запрещён из python_repl — используй прямой инструмент manage_self_settings.")

        if method == "save_media":
            return await self._do_save_media(
                args.get("source"),
                title=str(args.get("title") or "Медиа"),
                tags=str(args.get("tags") or ""),
                note=str(args.get("note") or ""),
            )

        if method == "list_media":
            return await c.db.search_media_vault(
                str(args.get("query") or ""), limit=max(1, min(40, int(args.get("limit") or 20))), chat_id=c.chat_id
            )

        if method == "send_saved_media":
            return await self._do_send_saved_media(int(args.get("media_id") or 0), str(args.get("caption") or ""))

        if method == "remember_user":
            return await self._do_remember_user(args.get("target", "sender"), str(args.get("fact") or ""))

        if method == "dossier":
            from .memory_agency import handle_memory_tool

            raw_d = await handle_memory_tool(self, "dossier", args)
            try:
                return json.loads(raw_d) if isinstance(raw_d, str) else raw_d
            except Exception:
                return {"ok": True, "raw": str(raw_d or "")}

        if method == "reverse_image_search":
            self._consume_rpc_budget("web", non_owner_max=12, owner_max=24)
            return await self._do_reverse_image_search(
                source_msg_id=int(args.get("source_msg_id") or 0),
                media_id=int(args.get("media_id") or 0),
                file_path=str(args.get("file_path") or ""),
                image_url=str(args.get("image_url") or ""),
                providers=args.get("providers") if isinstance(args.get("providers"), list) else None,
                max_results=int(args.get("max_results") or 8),
                crop=args.get("crop") if isinstance(args.get("crop"), list) else None,
                regions=args.get("regions") if isinstance(args.get("regions"), list) else None,
                frame_secs=args.get("frame_secs") if isinstance(args.get("frame_secs"), list) else None,
            )

        if method == "identify_audio":
            from ..media_identify import identify_audio_track

            tgt_a = args.get("target")
            raw_a = b""
            ext_a = ".mp4"
            if isinstance(tgt_a, int) or (isinstance(tgt_a, str) and tgt_a.strip().lstrip("#").isdigit()):
                mid_a = int(str(tgt_a).strip().lstrip("#"))
                if c.client is None:
                    return {"ok": False, "error": "telegram_client_unavailable"}
                m_a = await c.client.get_messages(c.chat_id, ids=mid_a)
                if not m_a or not m_a.media:
                    return {"ok": False, "error": f"В сообщении #{mid_a} нет аудио/видео"}
                _, ext_m, _ = await self._detect_media_meta(m_a)
                ext_a = f".{str(ext_m or 'mp4').lstrip('.')[:8]}"
                raw_a = await self._download_msg_media(m_a, max_bytes=20 * 1024 * 1024)
            elif tgt_a:
                fp_a, raw_a = self._read_ws_file(str(tgt_a), max_bytes=20 * 1024 * 1024)
                ext_a = fp_a.suffix.lower() or ".mp4"
            if not raw_a:
                return {"ok": False, "error": "Укажи target (#msg_id или путь в /workspace)"}
            return await identify_audio_track(raw_a)

        if method == "video_search":
            self._consume_rpc_budget("web", non_owner_max=12, owner_max=24)
            from ..media_identify import search_videos_ytdlp

            return await search_videos_ytdlp(
                str(args.get("query") or ""),
                max_results=int(args.get("max_results") or 5),
                platform=str(args.get("platform") or "youtube"),
            )

        if method == "chat_analytics":
            return await self._execute_inner("chat_analytics", args)

        if method == "style_consult":
            self._consume_rpc_budget("llm", non_owner_max=8, owner_max=20)
            return await self._execute_inner("style_consult", args)

        if method == "get_dossier":
            uid, dname, uname = await self._resolve_user(args.get("target", "sender"))
            facts_u = [r["statement"] for r in await c.memory_engine.get_active_facts_for_user(c.chat_id, uid, limit=20)] if c.memory_engine else []
            port_u = await c.memory_engine.get_user_portrait(c.chat_id, uid) if c.memory_engine else None
            out_gd: dict[str, Any] = {
                "user_id": uid,
                "display_name": dname,
                "username": uname,
                "facts": facts_u,
                "portrait": (port_u.get("portrait") if port_u else ""),
                "respect": int(port_u.get("respect") or 0) if port_u else 0,
                "trust": int(port_u.get("trust") or 0) if port_u else 0,
                "friction": int(port_u.get("friction") or 0) if port_u else 0,
            }
            if c.memory_engine is not None and uid:
                try:
                    from ..memory_engine.dossiers import get_dossier_360

                    d360 = await get_dossier_360(
                        c.memory_engine,
                        int(c.chat_id),
                        entity_key=f"u:{int(uid)}",
                        user_id=int(uid),
                        include_slavik_private=bool(c.effective_origin_is_dm),
                    )
                    if isinstance(d360, dict):
                        out_gd["dossier"] = d360
                        out_gd["sections"] = d360.get("sections") or {}
                        out_gd["preferences"] = (d360.get("sections") or {}).get("preferences") or {}
                        out_gd["boundaries"] = (d360.get("sections") or {}).get("boundaries") or {}
                except Exception:
                    pass
            return out_gd

        if method == "save_memory":
            title = str(args.get("title") or "").strip()[:160]
            content = str(args.get("content") or "").strip()[:2000]
            aliases = str(args.get("aliases") or "").strip()[:300]
            if not title or not content:
                raise ValueError("Нужны title и content")
            scope = self._memory_scope(args.get("scope"))
            raw_slug = str(args.get("slug") or "").strip() or f"mem_{uuid.uuid4().hex[:8]}"
            slug = re.sub(r"[^a-zA-Z0-9_-]", "_", raw_slug)[:64]
            await self._guard_lore_overwrite(slug, scope)
            img_path = ""
            if args.get("image_path"):
                src_fp, data = self._read_ws_file(str(args["image_path"]))
                ext = _safe_fname(src_fp.suffix.lstrip(".").lower(), "jpg")[:5]
                if ext not in ("jpg", "jpeg", "png", "webp"):
                    raise ValueError("Картинка для памяти должна быть jpg/png/webp")
                await self._assert_media_safe(data, label=f"lore:{slug}")
                fdir = c.settings.db_path.parent / "fandom"
                fdir.mkdir(parents=True, exist_ok=True)
                dst = fdir / f"{slug}.{ext}"
                dst.write_bytes(data)
                img_path = str(dst)
            await c.db.upsert_lore(slug, title, aliases, content, img_path, scope)
            return {"ok": True, "slug": slug, "scope": scope}

        if method == "search_memory":
            q = str(args.get("query") or "")
            mem_hits: list[dict[str, Any]] = []
            if c.memory_engine is not None and q.strip():
                s1 = await c.memory_engine.recall_system1(chat_id=c.chat_id, query=q, sender_id=c.sender_id, thread_id=c.thread_id)
                mem_hits = [{"id": x["id"], "family": x["family"], "kind": x["kind"], "statement": x["statement"]} for x in s1.facts_situations[:8]]
            return {
                "lore": await c.db.search_lore(q, limit=6, chat_id=c.chat_id),
                "media": await c.db.search_media_vault(q, limit=6, chat_id=c.chat_id),
                "memory": mem_hits,
            }

        raise ValueError(f"Неизвестный RPC метод песочницы: {method}")

    _HTML_BROWSER_IMAGE_CACHE: Optional[str] = None

    @classmethod
    async def _resolve_html_browser_image(cls, docker_bin: str) -> str:
        """Discover a local Playwright/Camoufox Docker image for zero-network HTML+JS verification."""
        env_img = str(os.environ.get("SLAVIK_HTML_BROWSER_IMAGE") or "").strip()
        if env_img:
            return env_img
        if cls._HTML_BROWSER_IMAGE_CACHE:
            return cls._HTML_BROWSER_IMAGE_CACHE
        proc = None
        try:
            proc = await asyncio.create_subprocess_exec(
                docker_bin, "images", "--format", "{{.Repository}}:{{.Tag}}",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            out_b, _ = await asyncio.wait_for(proc.communicate(), timeout=5.0)
            if proc.returncode != 0:
                return ""
            imgs = [ln.strip() for ln in (out_b or b"").decode("utf-8", errors="replace").splitlines() if ln.strip() and "<none>" not in ln]
        except Exception:
            if proc is not None and proc.returncode is None:
                try:
                    proc.kill()
                    await proc.wait()
                except Exception:
                    pass
            return ""
        # Preserve `docker images` recency order (newest first, avoiding string sort pitfalls like -9 > -10)
        slavik_imgs = [i for i in imgs if i.startswith("slavik-browser:")]
        camo_imgs = [i for i in imgs if i.startswith("ghcr.io/jo-inc/camofox-browser:")]
        chosen = (slavik_imgs or camo_imgs or [""])[0]
        if chosen:
            cls._HTML_BROWSER_IMAGE_CACHE = chosen
        return chosen

    async def _do_render_html_browser(
        self,
        *,
        path: str,
        output: str = "",
        width: int = 1280,
        height: int = 800,
        wait_ms: Optional[int] = None,
        actions: Optional[Sequence[dict[str, Any]]] = None,
        full_page: bool = False,
    ) -> dict[str, Any]:
        """Render & inspect a workspace HTML file inside an isolated one-shot locked-down Docker container
        (`--network=none --read-only --cap-drop=ALL --security-opt=no-new-privileges`).
        Prefers a real headless Camoufox/Playwright browser (`js_executed=True`, console/page errors,
        DOM layout metrics, localStorage via container-local loopback) and falls back cleanly to
        container WeasyPrint (`js_executed=False`) if no browser image is installed."""
        try:
            actions = validate_preview_actions(actions)
            if wait_ms is not None and type(wait_ms) is not int:
                raise ValueError("wait_ms must be an integer")
        except (ValueError, OverflowError) as exc:
            return {"ok": False, "error": str(exc), "action_results": []}
        c = self.ctx
        if c.sandbox is None:
            return {"ok": False, "error": "sandbox_unavailable"}

        import shutil as _shutil

        docker_bin = _shutil.which("docker")
        if not docker_bin:
            return {"ok": False, "error": "container_render_unavailable: docker_not_found"}

        ws_root = self._ws_root().resolve()
        src, allowed_src_root = c.sandbox.resolve_workspace_read(scope_for(c), path, is_owner=c.is_owner)
        if not src.is_file() or src.is_symlink() or src.suffix.lower() not in (".html", ".htm"):
            return {"ok": False, "error": "invalid_html_path"}
        if src.stat().st_size > 8 * 1024 * 1024:
            return {"ok": False, "error": "html_too_large"}

        vw = max(240, min(2400, int(width or 1280)))
        vh = max(240, min(2400, int(height or 800)))
        eff_wait_ms = max(50, min(5000, int(wait_ms if wait_ms is not None else 1500)))
        out_name = _safe_fname(output, f"preview_{src.stem}.png")
        if not out_name.lower().endswith(".png"):
            out_name += ".png"

        asset_exts = frozenset({
            ".html", ".htm", ".css", ".js", ".mjs", ".svg", ".png", ".jpg", ".jpeg", ".webp", ".gif",
            ".woff", ".woff2", ".ttf", ".otf", ".json",
        })
        from ..sandbox_repl import SANDBOX_IMAGE

        node_browser_script = r"""
const fs = require("fs");
const http = require("http");
const path = require("path");
const { firefox } = require("/app/node_modules/playwright-core");

const MIME = {
  ".html": "text/html; charset=utf-8", ".htm": "text/html; charset=utf-8",
  ".css": "text/css; charset=utf-8", ".js": "application/javascript; charset=utf-8",
  ".mjs": "application/javascript; charset=utf-8", ".json": "application/json; charset=utf-8",
  ".svg": "image/svg+xml", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
  ".webp": "image/webp", ".gif": "image/gif", ".woff": "font/woff", ".woff2": "font/woff2",
  ".ttf": "font/ttf", ".otf": "font/otf",
};

const [entryName, vwRaw, vhRaw, waitRaw, fullRaw] = process.argv.slice(1);
const vw = parseInt(vwRaw, 10) || 1280;
const vh = parseInt(vhRaw, 10) || 800;
const waitMs = Math.max(50, Math.min(5000, parseInt(waitRaw, 10) || 1500));
const fullPage = fullRaw === "1";
const inRoot = path.resolve("/in");
const missingLocalAssets = [];

const server = http.createServer((req, res) => {
  try {
    const clean = decodeURIComponent((req.url || "/").split("?")[0]).replace(/^\/+/, "") || entryName;
    const fp = path.resolve(inRoot, clean);
    if (fp !== inRoot && !fp.startsWith(inRoot + path.sep)) {
      res.writeHead(403); return res.end("forbidden");
    }
    if (!fs.existsSync(fp) || !fs.statSync(fp).isFile()) {
      if (missingLocalAssets.length < 15 && !missingLocalAssets.includes(clean)) {
        missingLocalAssets.push(clean.slice(0, 160));
      }
      res.writeHead(404); return res.end("not found");
    }
    const ext = path.extname(fp).toLowerCase();
    res.writeHead(200, { "Content-Type": MIME[ext] || "application/octet-stream" });
    fs.createReadStream(fp).pipe(res);
  } catch (e) {
    res.writeHead(500); res.end("err");
  }
});

const hardTimer = setTimeout(() => {
  console.error("browser_hard_timeout");
  process.exit(3);
}, 27000);

(async () => {
  await new Promise((ok) => server.listen(0, "127.0.0.1", ok));
  const port = server.address().port;
  const execPath = "/root/.cache/camoufox/camoufox-bin";
  const launchOpts = { headless: true, args: ["--headless"] };
  if (fs.existsSync(execPath)) launchOpts.executablePath = execPath;
  const browser = await firefox.launch(launchOpts);
  try {
    const context = await browser.newContext({ viewport: { width: vw, height: vh }, deviceScaleFactor: 1 });
    const page = await context.newPage();
    const consoleErrors = [];
    const pageErrors = [];
    const blockedExternal = [];
    await page.route("**/*", (route) => {
      const u = route.request().url();
      if (u.startsWith(`http://127.0.0.1:${port}/`) || u.startsWith("data:") || u.startsWith("blob:")) {
        return route.continue();
      }
      if (blockedExternal.length < 10) blockedExternal.push(u.slice(0, 160));
      return route.abort();
    });
    page.on("console", (msg) => {
      if (msg.type() === "error" && consoleErrors.length < 15) {
        consoleErrors.push(String(msg.text() || "").slice(0, 240));
      }
    });
    page.on("pageerror", (err) => {
      if (pageErrors.length < 15) {
        pageErrors.push(String(err && err.message ? err.message : err).slice(0, 240));
      }
    });
    await page.goto(`http://127.0.0.1:${port}/${encodeURIComponent(entryName)}`, {
      waitUntil: "load",
      timeout: 12000,
    });
    await page.waitForTimeout(waitMs);
    const actions = JSON.parse(fs.readFileSync("/actions.json", "utf8"));
    const actionResults = [];
    for (const [index, a] of actions.entries()) {
      const step = {index, type: a.type, ok: false, error: ""};
      actionResults.push(step);
      try {
        const el = a.selector ? page.locator(a.selector) : null;
        const opts = {timeout: 3000};
        switch (a.type) {
          case "click": await (el ? el.click(opts) : page.mouse.click(a.x, a.y)); break;
          case "fill": await el.fill(a.value, opts); break;
          case "press": await (el ? el.press(a.key, opts) : page.keyboard.press(a.key)); break;
          case "hover": await el.hover(opts); break;
          case "select": await el.selectOption({value: a.value}, opts); break;
          case "scroll": await (el ? el.scrollIntoViewIfNeeded(opts) : page.mouse.wheel(a.x, a.y)); break;
          case "wait_ms": await page.waitForTimeout(a.ms); break;
          default: throw new Error("invalid action type");
        }
        step.ok = true;
      } catch (err) {
        step.error = String(err.message || err);
        break;
      }
    }
    const metrics = await page.evaluate(() => {
      const de = document.documentElement;
      const body = document.body;
      const sw = Math.max(de ? de.scrollWidth : 0, body ? body.scrollWidth : 0);
      const cw = de ? de.clientWidth : window.innerWidth;
      const sh = Math.max(de ? de.scrollHeight : 0, body ? body.scrollHeight : 0);
      const textLen = (body && body.innerText ? body.innerText.trim().length : 0);
      const interactive = document.querySelectorAll('button,a[href],input,select,textarea,[role="button"]').length;
      return {
        title: String(document.title || "").slice(0, 120),
        scroll_width: sw,
        client_width: cw,
        scroll_height: sh,
        overflow_x: sw > cw + 1,
        dom_text_chars: textLen,
        interactive_elements: interactive,
      };
    });
    await page.screenshot({ path: "/out/shot.png", type: "png", fullPage });
    fs.writeFileSync(
      "/out/meta.json",
      JSON.stringify({
        ...metrics,
        action_results: actionResults,
        console_errors: consoleErrors,
        page_errors: pageErrors,
        blocked_external_urls: blockedExternal,
        missing_local_assets: missingLocalAssets,
      })
    );
  } finally {
    clearTimeout(hardTimer);
    await browser.close().catch(() => {});
    server.close();
  }
})().catch((err) => {
  clearTimeout(hardTimer);
  server.close();
  console.error(err && err.stack ? err.stack : String(err));
  process.exit(1);
});
"""

        render_script = (
            "import pathlib, sys, fitz, weasyprint\n"
            "src = pathlib.Path('/in') / sys.argv[1]\n"
            "vw, vh = int(sys.argv[2]), int(sys.argv[3])\n"
            "css = weasyprint.CSS(string=f'@page {{ size: {vw}px {vh}px; margin: 0; }}')\n"
            "pdf_p = '/tmp/render.pdf'\n"
            "weasyprint.HTML(filename=str(src), base_url='/in').write_pdf(pdf_p, stylesheets=[css])\n"
            "with fitz.open(pdf_p) as doc:\n"
            "    pix = doc[0].get_pixmap(dpi=144)\n"
            "    pix.save('/out/shot.png')\n"
        )
        renderer_used = "container_weasyprint"
        js_executed = False
        browser_meta: dict[str, Any] = {}
        fallback_reason = ""

        with tempfile.TemporaryDirectory(prefix="slavik_html_shot_") as td:
            td_p = Path(td)
            staged_dir = td_p / "site"
            out_dir = td_p / "out"
            out_png = out_dir / "shot.png"
            out_meta = out_dir / "meta.json"
            staged_dir.mkdir(parents=True, exist_ok=True)
            out_dir.mkdir(parents=True, exist_ok=True)
            try:
                staged_dir.chmod(0o755)
                out_dir.chmod(0o777)
            except Exception:
                pass

            # Copy target HTML + safe local asset tree (subdirectories included, O_NOFOLLOW safe reads, bounded size)
            src_parent = src.parent.resolve()
            copied_bytes = 0
            copied_files = 0
            staged_html = staged_dir / src.name
            try:
                raw_html = safe_read_workspace(src, max_bytes=8 * 1024 * 1024, root=allowed_src_root)
            except Exception:
                return {"ok": False, "error": "invalid_html_path"}
            staged_html.write_bytes(raw_html)
            copied_bytes += len(raw_html)
            copied_files += 1
            if src_parent.is_relative_to(allowed_src_root):
                walk_queue: list[tuple[Path, int]] = [(src_parent, 0)]
                while walk_queue and copied_files < 40 and copied_bytes < 12 * 1024 * 1024:
                    cur_dir, depth = walk_queue.pop(0)
                    try:
                        entries = sorted(cur_dir.iterdir())
                    except OSError:
                        continue
                    for item in entries:
                        if copied_files >= 40 or copied_bytes >= 12 * 1024 * 1024:
                            break
                        if item == src or item.is_symlink():
                            continue
                        if item.is_dir():
                            if depth < 4 and item.name not in (".git", "node_modules", "__pycache__", ".venv"):
                                try:
                                    if item.resolve().is_relative_to(allowed_src_root):
                                        walk_queue.append((item, depth + 1))
                                except OSError:
                                    pass
                            continue
                        if not item.is_file() or item.suffix.lower() not in asset_exts:
                            continue
                        try:
                            rel_p = item.relative_to(src_parent)
                            raw_asset = safe_read_workspace(item, max_bytes=4 * 1024 * 1024, root=allowed_src_root)
                            sz = len(raw_asset)
                            if sz <= 0 or (copied_bytes + sz) > 12 * 1024 * 1024:
                                continue
                            dst_asset = staged_dir / rel_p
                            dst_asset.parent.mkdir(parents=True, exist_ok=True)
                            dst_asset.write_bytes(raw_asset)
                            copied_bytes += sz
                            copied_files += 1
                        except Exception:
                            continue

            _cname_prefix = str(getattr(c.sandbox, "container_prefix", "") or "slavik-repl-")

            async def _cleanup_container(cname: str) -> None:
                if hasattr(c.sandbox, "_force_rm_container"):
                    try:
                        await c.sandbox._force_rm_container(cname)
                        return
                    except Exception:
                        pass
                try:
                    rm_p = await asyncio.create_subprocess_exec(
                        docker_bin, "rm", "-f", cname,
                        stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.DEVNULL,
                    )
                    await asyncio.wait_for(rm_p.wait(), timeout=5.0)
                except Exception:
                    pass

            browser_img = await self._resolve_html_browser_image(docker_bin)
            if browser_img:
                governor = getattr(c.sandbox, "governor", None)
                from contextlib import asynccontextmanager

                @asynccontextmanager
                async def _null_token():
                    yield True

                reserve_cm = governor.reserve("browser_session", wait=False) if governor is not None else _null_token()
                b_cname = f"{_cname_prefix}htmlb-{uuid.uuid4().hex[:10]}"
                action_file = td_p / "actions.json"
                action_file.write_text(json.dumps(actions, allow_nan=False), encoding="utf-8")
                browser_cmd = [
                    docker_bin, "run", "--rm", "--pull=never",
                    "--name", b_cname,
                    "--network=none",
                    "--read-only",
                    "--cap-drop=ALL",
                    "--security-opt=no-new-privileges",
                    "--memory=1024m",
                    "--memory-swap=1024m",
                    "--cpus=2.0",
                    "--pids-limit=256",
                    "--tmpfs", "/tmp:rw,nosuid,size=256m",
                    "--tmpfs", "/dev/shm:rw,nosuid,noexec,size=128m",
                    "-e", "HOME=/tmp",
                    "-e", "XDG_CONFIG_HOME=/tmp",
                    "-e", "XDG_CACHE_HOME=/tmp",
                    "-e", "MOZ_HEADLESS=1",
                    "-v", f"{action_file}:/actions.json:ro",
                    "-v", f"{staged_dir}:/in:ro",
                    "-v", f"{out_dir}:/out:rw",
                    "--entrypoint", "node",
                    browser_img,
                    "-e", node_browser_script,
                    "--", src.name, str(vw), str(vh), str(eff_wait_ms), ("1" if full_page else "0"),
                ]
                async with reserve_cm as b_token:
                    if b_token is None:
                        fallback_reason = "browser_slot_busy_or_low_ram"
                    else:
                        bproc = None
                        try:
                            bproc = await asyncio.create_subprocess_exec(
                                *browser_cmd,
                                stdout=asyncio.subprocess.DEVNULL,
                                stderr=asyncio.subprocess.PIPE,
                            )
                            _, b_stderr = await asyncio.wait_for(bproc.communicate(), timeout=30.0)
                        except asyncio.TimeoutError:
                            fallback_reason = "browser_render_timeout"
                        else:
                            if bproc.returncode == 0 and out_png.is_file() and out_png.stat().st_size >= 64:
                                renderer_used = "container_camoufox"
                                js_executed = True
                                if out_meta.is_file():
                                    try:
                                        browser_meta = json.loads(safe_read_workspace(out_meta, root=out_dir, max_bytes=2 * 1024 * 1024))
                                    except Exception:
                                        browser_meta = {}
                            else:
                                err_b = (b_stderr or b"").decode("utf-8", errors="replace").strip()[:180]
                                fallback_reason = f"browser_render_failed(rc={bproc.returncode}): {err_b}"
                                try:
                                    out_png.unlink(missing_ok=True)
                                except OSError:
                                    pass
                        finally:
                            if bproc is not None and bproc.returncode is None:
                                try:
                                    bproc.kill()
                                    await asyncio.shield(bproc.wait())
                                except Exception:
                                    pass
                                try:
                                    await asyncio.shield(_cleanup_container(b_cname))
                                except Exception:
                                    pass
            else:
                fallback_reason = "browser_image_unavailable"

            if not js_executed:
                w_cname = f"{_cname_prefix}htmlw-{uuid.uuid4().hex[:10]}"
                cmd = [
                    docker_bin, "run", "--rm", "--pull=never",
                    "--name", w_cname,
                    "--network=none",
                    "--read-only",
                    "--cap-drop=ALL",
                    "--security-opt=no-new-privileges",
                    "--memory=512m",
                    "--memory-swap=512m",
                    "--cpus=1.0",
                    "--pids-limit=32",
                    "--tmpfs", "/tmp:rw,noexec,nosuid,size=128m",
                    "-v", f"{staged_dir}:/in:ro",
                    "-v", f"{out_dir}:/out:rw",
                    SANDBOX_IMAGE,
                    "python3", "-c", render_script, src.name, str(vw), str(vh),
                ]
                proc = None
                try:
                    proc = await asyncio.create_subprocess_exec(
                        *cmd,
                        stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.PIPE,
                    )
                    _, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=25.0)
                except asyncio.TimeoutError:
                    return {"ok": False, "error": "container_render_timeout"}
                finally:
                    if proc is not None and proc.returncode is None:
                        try:
                            proc.kill()
                            await asyncio.shield(proc.wait())
                        except Exception:
                            pass
                        try:
                            await asyncio.shield(_cleanup_container(w_cname))
                        except Exception:
                            pass

                if proc.returncode != 0 or not out_png.is_file() or out_png.stat().st_size < 64:
                    err_s = (stderr_b or b"").decode("utf-8", errors="replace").strip()[:200]
                    return {"ok": False, "error": f"container_render_failed(rc={proc.returncode}): {err_s}"}

            png_bytes = safe_read_workspace(out_png, root=out_dir, max_bytes=20 * 1024 * 1024)
            if len(png_bytes) > 20 * 1024 * 1024:
                return {"ok": False, "error": "screenshot_too_large"}

        from PIL import Image
        with Image.open(io.BytesIO(png_bytes)) as im:
            real_w, real_h = im.size

        dest = c.sandbox.resolve_workspace_path(scope_for(c), out_name, is_owner=c.is_owner, for_write=True)
        safe_write_workspace(dest, png_bytes, root=ws_root)
        result_out: dict[str, Any] = {
            "ok": True,
            "path": f"/workspace/{dest.name}",
            "width": int(real_w),
            "height": int(real_h),
            "bytes": len(png_bytes),
            "renderer": renderer_used,
            "js_executed": js_executed,
            "full_page": bool(full_page) if js_executed else False,
        }
        if actions:
            result_out["action_results"] = browser_meta.get("action_results", []) if js_executed else []
            if not result_out["action_results"]:
                result_out["actions_error"] = fallback_reason or "browser_actions_unavailable"
        if js_executed and browser_meta:
            result_out.update({
                "console_errors": list(browser_meta.get("console_errors") or [])[:15],
                "page_errors": list(browser_meta.get("page_errors") or [])[:15],
                "scroll_width": int(browser_meta.get("scroll_width") or real_w),
                "client_width": int(browser_meta.get("client_width") or vw),
                "scroll_height": int(browser_meta.get("scroll_height") or real_h),
                "overflow_x": bool(browser_meta.get("overflow_x", False)),
                "dom_text_chars": int(browser_meta.get("dom_text_chars") or 0),
                "interactive_elements": int(browser_meta.get("interactive_elements") or 0),
            })
            if browser_meta.get("title"):
                result_out["title"] = str(browser_meta["title"])[:120]
            if browser_meta.get("blocked_external_urls"):
                result_out["blocked_external_urls"] = list(browser_meta["blocked_external_urls"])[:10]
            if browser_meta.get("missing_local_assets"):
                result_out["missing_local_assets"] = list(browser_meta["missing_local_assets"])[:15]
        elif fallback_reason:
            result_out["browser_fallback_reason"] = fallback_reason
        return result_out

    # ---------- Shared guarded actions (direct tools + sandbox RPC) ----------
