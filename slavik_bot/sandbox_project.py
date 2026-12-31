"""Read, package, inspect, preview, and test project files within the unprivileged REPL process."""

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import uuid
import zipfile
from pathlib import Path
from typing import Any, Optional, Sequence


_SKIP_DIR_NAMES = frozenset({".git", "__pycache__", ".pytest_cache", ".mypy_cache", "node_modules", ".venv"})
_SKIP_FILE_NAMES = frozenset({".DS_Store", "Thumbs.db"})
_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tiff"})
_VIDEO_EXTS = frozenset({".mp4", ".mkv", ".webm", ".mov", ".avi", ".m4v"})
_AUDIO_EXTS = frozenset({".mp3", ".ogg", ".wav", ".m4a", ".flac", ".opus", ".aac"})
_TEXT_EXTS = frozenset({
    ".py", ".rs", ".js", ".ts", ".jsx", ".tsx", ".json", ".md", ".txt", ".toml",
    ".yaml", ".yml", ".ini", ".cfg", ".sh", ".bat", ".cmd", ".c", ".cpp", ".h",
    ".hpp", ".go", ".java", ".kt", ".cs", ".css", ".scss", ".sql", ".xml", ".csv",
    ".env", ".gitignore", ".dockerfile", ".makefile", ".lock",
})


class ProjectCheckMixin:
    @staticmethod
    def _workspace_dir() -> Path:
        """Root supplied by the sandbox SDK."""
        return Path("/workspace")

    def _resolve_ws_target(self, path: str) -> tuple[Path, Path]:
        root = self._workspace_dir().resolve()
        raw = str(path or "").strip()
        if not raw:
            raise ValueError("Empty path")
        # Accept both relative ("proj/a.py") and sandbox-prefixed ("/workspace/proj/a.py") paths.
        ws_prefix = str(self._workspace_dir())
        if raw == ws_prefix or raw == "/workspace":
            rel = "."
        elif raw.startswith(ws_prefix + "/"):
            rel = raw[len(ws_prefix) + 1 :]
        elif raw.startswith("/workspace/"):
            rel = raw[len("/workspace/") :]
        else:
            rel = raw
        cand = root / rel
        if cand.is_symlink() and not cand.resolve().is_relative_to(root):
            raise ValueError(f"Symlink escapes workspace: {path}")
        target = cand.resolve()
        if not target.is_relative_to(root):
            raise ValueError(f"Path is outside workspace: {path}")
        return root, target

    def _resolve_ws_root_output(self, output: str, default_name: str, required_ext: str = "") -> tuple[Path, Path]:
        root = self._workspace_dir().resolve()
        raw = str(output or "").strip()
        if not raw:
            name = default_name
        else:
            ws_prefix = str(self._workspace_dir())
            if raw.startswith(ws_prefix + "/"):
                raw = raw[len(ws_prefix) + 1 :]
            elif raw.startswith("/workspace/"):
                raw = raw[len("/workspace/") :]
            p = Path(raw)
            if p.is_absolute() or len(p.parts) != 1 or p.name in ("", ".", ".."):
                raise ValueError(f"Output must be a top-level filename inside /workspace: {output}")
            name = p.name
        if required_ext and not name.lower().endswith(required_ext.lower()):
            name += required_ext
        dest = (root / name).resolve()
        if dest.parent != root:
            raise ValueError(f"Output escapes /workspace root: {output}")
        return root, dest

    def package_files(
        self,
        paths: str | Sequence[str],
        output: str = "",
    ) -> dict[str, Any]:
        """Package workspace files/directories into a verified top-level ZIP in /workspace.

        Always writes to /workspace root (so delivery tracking sees it), blocks traversal and
        external symlinks, avoids self-inclusion, and CRC-verifies the finished archive.
        """
        path_list = [paths] if isinstance(paths, (str, Path)) else list(paths or [])
        if not path_list:
            raise ValueError("paths must contain at least one file or directory")

        root = self._workspace_dir().resolve()
        resolved_inputs: list[Path] = []
        for raw_p in path_list:
            _, tgt = self._resolve_ws_target(str(raw_p))
            if not tgt.exists():
                raise FileNotFoundError(str(raw_p))
            resolved_inputs.append(tgt)

        if not output:
            stem = resolved_inputs[0].stem if len(resolved_inputs) == 1 else f"bundle_{uuid.uuid4().hex[:8]}"
            stem = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("._-") or f"bundle_{uuid.uuid4().hex[:8]}"
            default_name = f"{stem}.zip"
        else:
            default_name = f"bundle_{uuid.uuid4().hex[:8]}.zip"
        _, dest = self._resolve_ws_root_output(output, default_name, required_ext=".zip")

        entries: list[tuple[Path, str]] = []
        seen_arcnames: set[str] = set()
        skipped: list[str] = []

        def _add_file(fp: Path, arcname: str) -> None:
            if fp.is_symlink():
                target_real = fp.resolve()
                if not target_real.is_relative_to(root):
                    raise ValueError(f"Symlink escapes workspace: {fp}")
                fp = target_real
            else:
                fp = fp.resolve()
            if not fp.is_relative_to(root):
                raise ValueError(f"File escapes workspace: {fp}")
            if fp == dest or not fp.is_file():
                return
            norm_arc = arcname.replace("\\", "/").lstrip("/")
            if not norm_arc or norm_arc.startswith("../") or "/../" in f"/{norm_arc}":
                raise ValueError(f"Invalid archive member path: {arcname}")
            if norm_arc in seen_arcnames:
                return
            seen_arcnames.add(norm_arc)
            entries.append((fp, norm_arc))

        for tgt in resolved_inputs:
            if tgt.is_file():
                if tgt == dest:
                    continue
                arc = str(tgt.relative_to(root)) if tgt.parent != root else tgt.name
                _add_file(tgt, arc)
            elif tgt.is_dir():
                base_dir = tgt.parent if tgt != root else root
                for dirpath, dirnames, filenames in os.walk(tgt, followlinks=False):
                    dp = Path(dirpath)
                    kept_dirs = []
                    for d in sorted(dirnames):
                        dp_sub = dp / d
                        if d in _SKIP_DIR_NAMES or dp_sub.is_symlink():
                            skipped.append(str(dp_sub.relative_to(base_dir)) + "/")
                        else:
                            kept_dirs.append(d)
                    dirnames[:] = kept_dirs
                    for fname in sorted(filenames):
                        if fname in _SKIP_FILE_NAMES:
                            skipped.append(str((dp / fname).relative_to(base_dir)))
                            continue
                        fp = dp / fname
                        if fp.resolve() == dest:
                            skipped.append(str(fp.relative_to(base_dir)))
                            continue
                        rel = str(fp.relative_to(base_dir))
                        _add_file(fp, rel)

        if not entries:
            raise ValueError("No files found to package")

        tmp_dest = root / f".tmp_pkg_{uuid.uuid4().hex[:10]}.zip"
        try:
            with zipfile.ZipFile(tmp_dest, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
                for fp, arc in entries:
                    zf.write(fp, arcname=arc)
            with zipfile.ZipFile(tmp_dest, "r") as zf:
                bad_member = zf.testzip()
                if bad_member is not None:
                    raise RuntimeError(f"Archive CRC check failed on member: {bad_member}")
                arc_files = zf.namelist()
            os.replace(tmp_dest, dest)
        except Exception:
            tmp_dest.unlink(missing_ok=True)
            raise

        raw_bytes = dest.read_bytes()
        return {
            "ok": True,
            "path": f"/workspace/{dest.name}",
            "files": arc_files,
            "file_count": len(arc_files),
            "skipped": skipped[:50],
            "bytes": len(raw_bytes),
            "sha256": hashlib.sha256(raw_bytes).hexdigest(),
            "archive_verified": True,
        }

    def inspect_artifact(self, path: str) -> dict[str, Any]:
        """Inspect a workspace file, directory, or archive and return verifiable factual metadata."""
        root, target = self._resolve_ws_target(path)
        rel_str = "." if target == root else str(target.relative_to(root))
        ws_path = "/workspace" if rel_str == "." else f"/workspace/{rel_str}"
        if not target.exists():
            return {"ok": False, "exists": False, "path": ws_path, "error": f"Not found: {path}"}

        if target.is_dir():
            chk = self.check_project(rel_str)
            files = chk.get("files") or []
            return {
                "ok": True,
                "exists": True,
                "path": ws_path,
                "kind": "dir",
                "file_count": len(files),
                "files": files[:200],
                "files_truncated": len(files) > 200,
                "has_readme": any(Path(f).name.lower().startswith("readme") for f in files),
                "syntax": chk.get("syntax") or [],
                "imports": chk.get("imports") or [],
            }

        ext = target.suffix.lower()
        size = target.stat().st_size
        raw_sha = hashlib.sha256(target.read_bytes()).hexdigest() if size <= 50_000_000 else ""
        base: dict[str, Any] = {
            "ok": True,
            "exists": True,
            "path": ws_path,
            "name": target.name,
            "ext": ext,
            "bytes": size,
            "sha256": raw_sha,
        }

        if ext == ".zip" or zipfile.is_zipfile(target):
            base["kind"] = "zip"
            try:
                with zipfile.ZipFile(target, "r") as zf:
                    bad = zf.testzip()
                    infos = zf.infolist()
                    names = [i.filename for i in infos if not i.is_dir()]
                    uncomp = sum(i.file_size for i in infos)
                chk = self.check_project(rel_str)
                base.update(
                    archive_verified=(bad is None),
                    corrupt_member=bad,
                    file_count=len(names),
                    files=names[:200],
                    files_truncated=len(names) > 200,
                    uncompressed_bytes=uncomp,
                    has_readme=any(Path(n).name.lower().startswith("readme") for n in names),
                    syntax=chk.get("syntax") or [],
                    imports=chk.get("imports") or [],
                )
            except Exception as exc:
                base.update(ok=False, archive_verified=False, error=str(exc))
            return base

        if ext in _IMAGE_EXTS:
            base["kind"] = "image"
            try:
                from PIL import Image

                with Image.open(target) as im:
                    base.update(
                        width=im.width,
                        height=im.height,
                        mode=im.mode,
                        format=im.format or ext.lstrip(".").upper(),
                        animated=bool(getattr(im, "is_animated", False)),
                        frames=int(getattr(im, "n_frames", 1) or 1),
                    )
            except Exception as exc:
                base.update(ok=False, error=f"Image decode error: {exc}")
            return base

        if ext in _VIDEO_EXTS or ext in _AUDIO_EXTS:
            base["kind"] = "video" if ext in _VIDEO_EXTS else "audio"
            try:
                proc = subprocess.run(
                    [
                        "ffprobe", "-v", "error", "-print_format", "json",
                        "-show_format", "-show_streams", str(target),
                    ],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    timeout=15,
                )
                if proc.returncode == 0 and proc.stdout:
                    info = json.loads(proc.stdout.decode("utf-8", errors="replace"))
                    streams = info.get("streams") or []
                    v_streams = [s for s in streams if s.get("codec_type") == "video"]
                    a_streams = [s for s in streams if s.get("codec_type") == "audio"]
                    dur_raw = (info.get("format") or {}).get("duration")
                    base.update(
                        duration_sec=round(float(dur_raw), 2) if dur_raw else 0.0,
                        has_video=bool(v_streams),
                        has_audio=bool(a_streams),
                        codecs=[s.get("codec_name") for s in streams if s.get("codec_name")],
                        width=int(v_streams[0].get("width") or 0) if v_streams else 0,
                        height=int(v_streams[0].get("height") or 0) if v_streams else 0,
                    )
                else:
                    base["probe_error"] = proc.stderr.decode("utf-8", errors="replace")[:200]
            except Exception as exc:
                base["probe_error"] = str(exc)
            return base

        if ext == ".pdf":
            base["kind"] = "pdf"
            try:
                import fitz  # PyMuPDF

                with fitz.open(str(target)) as doc:
                    pages = len(doc)
                    txt_chars = sum(len(doc[i].get_text("text") or "") for i in range(min(pages, 10)))
                base.update(pages=pages, has_text=txt_chars > 0, sample_text_chars=txt_chars)
            except Exception:
                try:
                    from pypdf import PdfReader

                    reader = PdfReader(str(target))
                    pages = len(reader.pages)
                    txt_chars = sum(len(reader.pages[i].extract_text() or "") for i in range(min(pages, 10)))
                    base.update(pages=pages, has_text=txt_chars > 0, sample_text_chars=txt_chars)
                except Exception as exc:
                    base.update(ok=False, error=f"PDF inspect error: {exc}")
            return base

        if ext in (".html", ".htm"):
            base["kind"] = "html"
            text = target.read_text(encoding="utf-8", errors="replace")
            title_m = re.search(r"<title[^>]*>(.*?)</title>", text, re.I | re.S)
            ext_urls = list(dict.fromkeys(re.findall(r"""(?:src|href)\s*=\s*['"](https?://[^'"]+)['"]""", text, re.I)))
            scripts = re.findall(r"<script\b", text, re.I)
            base.update(
                lines=text.count("\n") + 1,
                title=re.sub(r"\s+", " ", title_m.group(1)).strip()[:120] if title_m else "",
                external_urls=ext_urls[:30],
                external_url_count=len(ext_urls),
                script_tag_count=len(scripts),
                has_canvas=bool(re.search(r"<canvas\b", text, re.I)),
                has_svg=bool(re.search(r"<svg\b", text, re.I)),
            )
            return base

        if ext == ".svg":
            base["kind"] = "svg"
            text = target.read_text(encoding="utf-8", errors="replace")
            vb = re.search(r"""viewBox\s*=\s*['"]([^'"]+)['"]""", text, re.I)
            w_m = re.search(r"""<svg[^>]*\bwidth\s*=\s*['"]([^'"]+)['"]""", text, re.I)
            h_m = re.search(r"""<svg[^>]*\bheight\s*=\s*['"]([^'"]+)['"]""", text, re.I)
            base.update(
                view_box=vb.group(1) if vb else "",
                svg_width=w_m.group(1) if w_m else "",
                svg_height=h_m.group(1) if h_m else "",
                element_count=len(re.findall(r"<(?:path|rect|circle|ellipse|line|polygon|polyline|text|g)\b", text, re.I)),
            )
            return base

        if ext in _TEXT_EXTS or size <= 256_000:
            raw_b = target.read_bytes()
            if b"\x00" not in raw_b[:4096]:
                base["kind"] = "text"
                text = raw_b.decode("utf-8", errors="replace")
                base.update(lines=text.count("\n") + 1, chars=len(text))
                if ext == ".json":
                    try:
                        json.loads(text)
                        base["valid_json"] = True
                    except ValueError as exc:
                        base["valid_json"] = False
                        base["json_error"] = str(exc)
                elif ext == ".py":
                    try:
                        compile(raw_b, target.name, "exec")
                        base["syntax_ok"] = True
                    except SyntaxError as exc:
                        base["syntax_ok"] = False
                        base["syntax_error"] = str(exc)
                return base

        base["kind"] = "binary"
        return base

    def look(self, path: str, crop=None, label: str = "", pin: bool = False) -> dict:
        """Observe a workspace image in this turn, optionally cropped [x,y,w,h]."""
        rpc = self._rpc_invoke
        return rpc("look", path=str(path), crop=crop, label=str(label), pin=bool(pin))

    observe = look

    def render_preview(
        self,
        path: str,
        output: str = "",
        viewport: Optional[Sequence[int]] = None,
        pages: Optional[Sequence[int]] = None,
        full_page: bool = False,
        observe: bool = False,
        actions: Optional[Sequence[dict[str, Any]]] = None,
        wait_ms: Optional[int] = None,
    ) -> dict[str, Any]:
        """Render and optionally attach the exact resulting preview to this tool call."""
        options = {}
        if actions is not None:
            options["actions"] = actions
        if wait_ms is not None:
            options["wait_ms"] = wait_ms
        result = self._render_preview(path, output, viewport, pages, full_page, **options)
        if observe and result.get("ok"):
            result["observation"] = self.look(result["path"])
        return result

    def _render_preview(self, path, output, viewport, pages, full_page, *, actions=None, wait_ms=None):
        """Render a PNG preview into /workspace root for SVG, PDF, HTML, video, GIF, or image.

        HTML uses an isolated zero-network headless browser (`js_executed=True`, returning real
        `console_errors`, `page_errors`, `overflow_x`, `scroll_width`, `scroll_height`,
        `dom_text_chars`, `interactive_elements`, optional `full_page=True`), falling back honestly
        to static WeasyPrint (`js_executed=False`) if no browser container image is available.
        """
        root, target = self._resolve_ws_target(path)
        if not target.is_file():
            raise FileNotFoundError(path)
        stem = re.sub(r"[^A-Za-z0-9._-]+", "_", target.stem).strip("._-") or "artifact"
        _, dest = self._resolve_ws_root_output(output, f"preview_{stem}.png", required_ext=".png")
        ext = target.suffix.lower()

        if actions and (ext not in (".html", ".htm") or pages):
            return {"ok": False, "error": "actions_require_browser_html"}

        def _img_result(renderer: str, **extra: Any) -> dict[str, Any]:
            from PIL import Image

            with Image.open(dest) as im:
                w, h = im.size
            return {
                "ok": True,
                "path": f"/workspace/{dest.name}",
                "width": w,
                "height": h,
                "bytes": dest.stat().st_size,
                "renderer": renderer,
                "js_executed": False,
                **extra,
            }

        if ext == ".svg":
            import cairosvg

            kw: dict[str, Any] = {"url": str(target), "write_to": str(dest)}
            if viewport and len(viewport) == 2:
                kw["output_width"] = max(64, min(4096, int(viewport[0])))
                kw["output_height"] = max(64, min(4096, int(viewport[1])))
            cairosvg.svg2png(**kw)
            return _img_result("cairosvg")

        if ext == ".pdf":
            import fitz
            from PIL import Image

            with fitz.open(str(target)) as doc:
                total = len(doc)
                req_pages = [p for p in (pages or [1]) if isinstance(p, int) and 1 <= p <= total]
                if not req_pages:
                    req_pages = [1] if total else []
                if not req_pages:
                    return {"ok": False, "error": "PDF has 0 pages", "renderer": "pymupdf", "js_executed": False}
                imgs = []
                for pno in req_pages[:6]:
                    pix = doc[pno - 1].get_pixmap(dpi=144)
                    imgs.append(Image.frombytes("RGB", [pix.width, pix.height], pix.samples))
            if len(imgs) == 1:
                imgs[0].save(dest, "PNG")
            else:
                cols = 2 if len(imgs) <= 4 else 3
                rows = (len(imgs) + cols - 1) // cols
                tw, th = max(i.width for i in imgs), max(i.height for i in imgs)
                sheet = Image.new("RGB", (cols * tw, rows * th), (245, 245, 245))
                for idx, im in enumerate(imgs):
                    sheet.paste(im, ((idx % cols) * tw, (idx // cols) * th))
                sheet.save(dest, "PNG")
            return _img_result("pymupdf", pages_rendered=req_pages[:6], total_pages=total)

        if ext in (".html", ".htm"):
            html_txt = target.read_text(encoding="utf-8", errors="replace")
            has_scripts = bool(re.search(r"<script\b", html_txt, re.I))
            vw = max(200, min(2400, int(viewport[0]))) if (viewport and len(viewport) == 2) else 1280
            vh = max(200, min(2400, int(viewport[1]))) if (viewport and len(viewport) == 2) else 800
            rpc_fn = getattr(self, "_rpc_invoke", None)
            if callable(rpc_fn) and not pages:
                try:
                    rel_src = target.relative_to(root).as_posix()
                    rpc_kw: dict[str, Any] = {
                        "path": rel_src,
                        "output": dest.name,
                        "width": vw,
                        "height": vh,
                    }
                    if full_page:
                        rpc_kw["full_page"] = True
                    if actions is not None:
                        rpc_kw["actions"] = actions
                    if wait_ms is not None:
                        rpc_kw["wait_ms"] = wait_ms
                    br = rpc_fn("render_html_browser", **rpc_kw)
                    if actions and isinstance(br, dict) and not br.get("ok"):
                        return br
                    if isinstance(br, dict) and br.get("ok") and dest.is_file():
                        out_br: dict[str, Any] = {
                            "ok": True,
                            "path": f"/workspace/{dest.name}",
                            "width": int(br.get("width") or vw),
                            "height": int(br.get("height") or vh),
                            "bytes": int(br.get("bytes") or dest.stat().st_size),
                            "renderer": str(br.get("renderer") or "chromium_headless"),
                            "js_executed": bool(br.get("js_executed", True)),
                            "has_scripts": has_scripts,
                        }
                        for extra_k in (
                            "full_page", "console_errors", "page_errors", "scroll_width",
                            "client_width", "scroll_height", "overflow_x", "dom_text_chars",
                            "interactive_elements", "title", "blocked_external_urls",
                            "missing_local_assets", "browser_fallback_reason", "action_results", "actions_error",
                        ):
                            if extra_k in br:
                                out_br[extra_k] = br[extra_k]
                        return out_br
                except Exception as exc:
                    if actions:
                        return {"ok": False, "error": str(exc)}
            if actions:
                return {"ok": False, "error": "browser_unavailable", "action_results": []}

            import fitz
            import weasyprint

            stylesheets = []
            if viewport and len(viewport) == 2:
                stylesheets.append(weasyprint.CSS(string=f"@page {{ size: {vw}px {vh}px; margin: 0; }}"))
            with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tf:
                tmp_pdf = Path(tf.name)
            try:
                weasyprint.HTML(filename=str(target), base_url=str(target.parent)).write_pdf(
                    str(tmp_pdf), stylesheets=stylesheets or None
                )
                with fitz.open(str(tmp_pdf)) as doc:
                    total = len(doc)
                    pno = (pages[0] if pages and 1 <= pages[0] <= total else 1) if total else 0
                    if not pno:
                        return {"ok": False, "error": "WeasyPrint produced 0 pages", "renderer": "weasyprint", "js_executed": False}
                    pix = doc[pno - 1].get_pixmap(dpi=144)
                    pix.save(str(dest))
            finally:
                tmp_pdf.unlink(missing_ok=True)
            return _img_result("weasyprint", has_scripts=has_scripts, total_pages=total)

        if ext == ".gif":
            from PIL import Image, ImageOps

            with Image.open(target) as im:
                n_frames = max(1, int(getattr(im, "n_frames", 1) or 1))
                idxs = sorted({min(n_frames - 1, int(i * (n_frames - 1) / max(1, min(6, n_frames) - 1))) for i in range(min(6, n_frames))})
                tiles = []
                for fi in idxs:
                    im.seek(fi)
                    tiles.append(ImageOps.contain(im.convert("RGB"), (480, 480)))
            cols = min(3, len(tiles))
            rows = (len(tiles) + cols - 1) // cols
            tw, th = max(t.width for t in tiles), max(t.height for t in tiles)
            sheet = Image.new("RGB", (cols * tw, rows * th), (18, 20, 26))
            for idx, tile in enumerate(tiles):
                sheet.paste(tile, ((idx % cols) * tw, (idx // cols) * th))
            sheet.save(dest, "PNG")
            return _img_result("pillow_gif_sheet", frames_sampled=len(tiles), total_frames=n_frames)

        if ext in _VIDEO_EXTS:
            from PIL import Image, ImageOps

            with tempfile.TemporaryDirectory() as tmp:
                pattern = str(Path(tmp) / "f_%02d.jpg")
                subprocess.run(
                    [
                        "ffmpeg", "-y", "-i", str(target),
                        "-vf", "fps=1/2,scale=480:-2", "-frames:v", "6", pattern,
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=30,
                )
                frame_paths = sorted(Path(tmp).glob("f_*.jpg"))
                if not frame_paths:
                    subprocess.run(
                        ["ffmpeg", "-y", "-i", str(target), "-frames:v", "1", str(Path(tmp) / "f_01.jpg")],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=20,
                    )
                    frame_paths = sorted(Path(tmp).glob("f_*.jpg"))
                if not frame_paths:
                    return {"ok": False, "error": "No video frames decoded", "renderer": "ffmpeg_contact_sheet", "js_executed": False}
                tiles = [ImageOps.contain(Image.open(fp).convert("RGB"), (480, 480)) for fp in frame_paths]
            cols = min(3, len(tiles))
            rows = (len(tiles) + cols - 1) // cols
            tw, th = max(t.width for t in tiles), max(t.height for t in tiles)
            sheet = Image.new("RGB", (cols * tw, rows * th), (18, 20, 26))
            for idx, tile in enumerate(tiles):
                sheet.paste(tile, ((idx % cols) * tw, (idx // cols) * th))
            sheet.save(dest, "PNG")
            return _img_result("ffmpeg_contact_sheet", frames_sampled=len(tiles))

        if ext in _IMAGE_EXTS:
            from PIL import Image, ImageOps

            with Image.open(target) as im:
                out_im = im.convert("RGBA") if im.mode in ("RGBA", "LA", "P") else im.convert("RGB")
                if viewport and len(viewport) == 2:
                    out_im = ImageOps.contain(out_im, (max(64, int(viewport[0])), max(64, int(viewport[1]))))
                out_im.save(dest, "PNG")
            return _img_result("pillow")

        return {"ok": False, "error": f"Preview not supported for extension: {ext or 'none'}", "renderer": "none", "js_executed": False}

    def check_project(self, path: str, commands=None, timeout=30):
        """Inspect a delivered archive/tree. Runs explicit argv only inside this sandbox."""
        import ast

        root, target = self._resolve_ws_target(path)
        if not target.exists():
            raise FileNotFoundError(path)
        result = dict(files=[], syntax=[], imports=[], runs=[], archive=None)
        with tempfile.TemporaryDirectory() as tmp:
            base = target
            if target.is_file():
                result["sha256"] = hashlib.sha256(target.read_bytes()).hexdigest()
                if zipfile.is_zipfile(target):
                    base = Path(tmp)
                    with zipfile.ZipFile(target) as z:
                        if any(
                            not (base / n).resolve().is_relative_to(base)
                            for n in z.namelist()
                        ):
                            raise ValueError("invalid archive path")
                        if (
                            sum(m.file_size for m in z.infolist())
                            > shutil.disk_usage(tmp).free
                        ):
                            raise ValueError("insufficient space")
                        z.extractall(base)
                        result["archive"] = "extracted"
            dependencies = set()
            for f in [base] if base.is_file() else sorted(base.rglob("*")):
                if not f.is_file() or not f.resolve().is_relative_to(base):
                    continue
                name = str(f.relative_to(base)) if base != f else f.name
                result["files"].append(name)
                if f.suffix == ".py":
                    try:
                        src = f.read_bytes()
                        compile(src, name, "exec")
                        tree = ast.parse(src)
                        for node in ast.walk(tree):
                            if isinstance(node, ast.Import):
                                dependencies.update(
                                    a.name.split(".")[0] for a in node.names
                                )
                            elif (
                                isinstance(node, ast.ImportFrom)
                                and node.module
                                and not node.level
                            ):
                                dependencies.add(node.module.split(".")[0])
                        result["syntax"].append(dict(file=name, ok=True))
                    except (SyntaxError, ValueError) as exc:
                        result["syntax"].append(
                            dict(file=name, ok=False, error=str(exc))
                        )
            result["imports"] = sorted(dependencies)
            for argv in commands or []:
                if (
                    not isinstance(argv, list)
                    or not all(isinstance(a, str) for a in argv)
                    or not argv
                ):
                    raise ValueError("Use lists of arguments")
                try:
                    proc = subprocess.run(
                        argv,
                        cwd=base if base.is_dir() else base.parent,
                        stdin=subprocess.DEVNULL,
                        stderr=subprocess.STDOUT,
                        stdout=subprocess.PIPE,
                        timeout=timeout,
                    )
                    result["runs"].append(
                        dict(
                            argv=argv,
                            exit=proc.returncode,
                            tail=proc.stdout[-3000:].decode(errors="replace"),
                        )
                    )
                except (subprocess.TimeoutExpired, OSError) as exc:
                    result["runs"].append(dict(argv=argv, exit=None, error=str(exc)))
        return result
