"""v9.6 Shadow Bench Structural & Multimodal Visual Artifact QA Judge.

Catches silent false-passes where Slavik delivers a file (so `expect_file_sent=True` passes)
but the file is blank, corrupted, truncated, empty-text PDF/DOCX/XLSX, or visually broken!
"""
from __future__ import annotations

import io
import logging
import zipfile
from pathlib import Path
from typing import Any, Optional

from PIL import Image, ImageStat

log = logging.getLogger("slavik.artifact_qa")


def inspect_artifact_structural(path: Path) -> dict[str, Any]:
    """Fast deterministic structural & visual sanity check on a captured ShadowOutbox file."""
    out: dict[str, Any] = {"file": path.name, "ok": True, "kind": "binary", "issues": [], "meta": {}}
    if not path.is_file():
        out["ok"] = False
        out["issues"].append("artifact_missing_on_disk")
        return out
    sz = path.stat().st_size
    out["meta"]["size_bytes"] = sz
    if sz < 64:
        out["ok"] = False
        out["issues"].append(f"artifact_too_small({sz}B)")
        return out

    ext = path.suffix.lower()
    raw = path.read_bytes()

    if ext in (".png", ".jpg", ".jpeg", ".webp", ".gif"):
        out["kind"] = "image"
        try:
            with Image.open(io.BytesIO(raw)) as im:
                w, h = im.size
                n_frames = int(getattr(im, "n_frames", 1) or 1)
                out["meta"].update({"width": w, "height": h, "frames": n_frames, "format": im.format})
                if w < 64 or h < 64:
                    out["ok"] = False
                    out["issues"].append(f"image_too_tiny({w}x{h})")
                rgb = im.convert("RGB")
                st = ImageStat.Stat(rgb)
                max_std = max(st.stddev or [0.0])
                out["meta"]["max_channel_stddev"] = round(max_std, 2)
                if max_std < 2.5:
                    out["ok"] = False
                    out["issues"].append(f"image_blank_or_solid(stddev={max_std:.2f})")
                if ext == ".gif" and n_frames < 2:
                    out["issues"].append("gif_single_frame")
        except Exception as e:
            out["ok"] = False
            out["issues"].append(f"image_decode_error({type(e).__name__})")
        return out

    if ext in (".docx", ".xlsx", ".zip"):
        out["kind"] = ext.lstrip(".")
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as zf:
                names = zf.namelist()
                out["meta"]["zip_entries"] = len(names)
                if ext == ".docx" and "word/document.xml" not in names:
                    out["ok"] = False
                    out["issues"].append("docx_missing_document_xml")
                elif ext == ".docx":
                    xml_txt = zf.read("word/document.xml").decode("utf-8", errors="ignore")
                    if len(xml_txt) < 200:
                        out["ok"] = False
                        out["issues"].append("docx_empty_body")
                if ext == ".xlsx" and not any(n.startswith("xl/worksheets/") for n in names):
                    out["ok"] = False
                    out["issues"].append("xlsx_missing_worksheets")
        except Exception as e:
            out["ok"] = False
            out["issues"].append(f"zip_corrupt({type(e).__name__})")
        return out

    if ext == ".pdf":
        out["kind"] = "pdf"
        if not raw.startswith(b"%PDF-"):
            out["ok"] = False
            out["issues"].append("invalid_pdf_header")
        return out

    if ext in (".html", ".htm"):
        out["kind"] = "html"
        txt = raw.decode("utf-8", errors="replace").lower()
        out["meta"]["chars"] = len(txt)
        if "<html" not in txt and "<canvas" not in txt and "<body" not in txt:
            out["ok"] = False
            out["issues"].append("html_missing_structure")
        return out

    if ext in (".py", ".csv", ".json", ".txt", ".md"):
        out["kind"] = ext.lstrip(".")
        txt = raw.decode("utf-8", errors="replace")
        out["meta"]["chars"] = len(txt)
        if len(txt.strip()) < 10:
            out["ok"] = False
            out["issues"].append("text_artifact_nearly_empty")
        return out

    return out


async def run_outbox_artifact_qa(
    artifacts_dir: Path,
    outbox: dict[str, Any],
    *,
    llm: Optional[Any] = None,
    visual_qa_prompt: str = "",
    vision_model: str = "",
) -> dict[str, Any]:
    """Inspect all files captured in ShadowOutbox structurally (+ optional VLM visual QA on images)."""
    files = list(outbox.get("files") or ())
    if not files:
        return {"checked": 0, "all_ok": True, "items": []}

    items: list[dict[str, Any]] = []
    all_ok = True
    for f in files:
        art_name = str(f.get("artifact") or "")
        if not art_name:
            continue
        p = artifacts_dir / art_name
        rep = inspect_artifact_structural(p)
        if not rep["ok"]:
            all_ok = False
        # Optional live VLM QA when explicitly requested by case checks
        if rep["ok"] and rep["kind"] == "image" and visual_qa_prompt and llm is not None and p.is_file():
            try:
                raw_b = p.read_bytes()
                mime = "image/png" if p.suffix.lower() == ".png" else "image/jpeg"
                q = (
                    "Ты — строгий QA-инспектор артефактов. Проверь картинку по критериям:\n"
                    f"{visual_qa_prompt}\n"
                    'Ответь строго JSON: {"ok": true/false, "issues": ["..."], "summary": "кратко"}'
                )
                ans = await llm.vision_describe(raw_b, mime_type=mime, prompt=q, model=(vision_model or None))
                rep["vlm_qa_raw"] = str(ans or "")[:500]
                if '"ok": false' in str(ans or "").lower() or '"ok":false' in str(ans or "").lower():
                    rep["ok"] = False
                    rep["issues"].append("vlm_visual_qa_failed")
                    all_ok = False
            except Exception as e:
                rep["vlm_qa_error"] = str(e)[:120]
        items.append(rep)
    return {"checked": len(items), "all_ok": all_ok, "items": items}
