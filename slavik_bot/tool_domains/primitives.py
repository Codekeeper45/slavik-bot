"""v9.6 Orthogonal Fundamental Tool Primitives (zero overlap with existing 45 tools):
  1. read_skill          — <1ms host-level playbook & sandbox SDK inspector (no Docker boot!)
  2. inspect_attachment  — ~30ms host-level document/PDF/DOCX/XLSX/CSV/ZIP/code/APK reader (no Docker boot!)
  3. chat_sql            — isolated, query_only=ON analytical SQL over current chat's `chat_messages` (~10ms over 25k msgs!)
  4. live_quote          — deterministic real-time FX / Crypto / NBK / Weather / IANA Timezone oracle (~180ms, exact UTC!)
  5. telegram_poll       — native Telegram Poll & Quiz sender (`InputMediaPoll`)
"""
from __future__ import annotations

from ..forum_delivery import send_in_topic

import asyncio
import csv
import inspect
import io
import json
import logging
import re
import sqlite3
import tarfile
import threading
import time
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional, Sequence
from zoneinfo import ZoneInfo

import httpx

log = logging.getLogger("slavik.primitives")

TZ_LOCAL = timezone(timedelta(hours=5))

# ==============================================================================
# 1. read_skill — Host-side zero-Docker skill & SDK signature reader
# ==============================================================================


def exec_read_skill(
    *,
    name: str = "",
    names: Optional[Sequence[str]] = None,
    include_api_help: Optional[Sequence[str]] = None,
    skills_dir: Optional[Path] = None,
) -> str:
    """Read one or more skill playbooks from `skills/*.md` and/or sandbox SDK signatures in <1ms without booting Docker."""
    sdir = skills_dir or (Path(__file__).resolve().parent.parent.parent / "skills")
    req_names: list[str] = []
    if name and str(name).strip():
        req_names.append(str(name).strip())
    for n in (names or ()):
        ns = str(n or "").strip()
        if ns and ns not in req_names:
            req_names.append(ns)

    help_topics: list[str] = [str(t or "").strip() for t in (include_api_help or ()) if str(t or "").strip()]
    sections: list[str] = []

    if not req_names and not help_topics:
        if not sdir.is_dir():
            return "Папка skills/ не найдена."
        lines = ["Доступные плейбуки (скиллы) Славика (читаются мгновенно без Docker):"]
        for fp in sorted(sdir.glob("*.md")):
            try:
                first = fp.read_text(encoding="utf-8").splitlines()[0].lstrip("# ").strip()
            except Exception:
                first = fp.stem
            lines.append(f"- `{fp.stem}`: {first}")
        return "\n".join(lines)

    if req_names:
        if not sdir.is_dir():
            sections.append("Папка skills/ не найдена.")
        else:
            all_files = sorted(sdir.glob("*.md"))
            for raw_q in req_names[:5]:
                base, _, section = raw_q.partition("#")
                q = base.lower().removesuffix(".md")
                matches = [fp for fp in all_files if fp.stem.lower() == q]
                if not matches and q:
                    matches = [fp for fp in all_files if q in fp.stem.lower()]
                if not matches and q:
                    for fp in all_files:
                        try:
                            with fp.open(encoding="utf-8") as stream:
                                if q in stream.read(260).lower():
                                    matches.append(fp)
                        except (OSError, UnicodeError):
                            continue
                if len(matches) > 1:
                    sections.append("Совпадения: " + ", ".join(fp.stem for fp in matches))
                elif matches:
                    fp = matches[0]
                    try:
                        txt = fp.read_text(encoding="utf-8")
                    except (OSError, UnicodeError) as e:
                        sections.append(f"Ошибка чтения скилла '{raw_q}': {e}")
                        continue
                    headings = list(re.finditer(r"^##[ \t]+(.+)$", txt, re.M))
                    toc = {}
                    for i, heading in enumerate(headings):
                        label = heading[1].strip()
                        number = re.match(r"(\d+)[.)]\s", label)
                        key = number[1] if number else label
                        end = headings[i + 1].start() if i + 1 < len(headings) else len(txt)
                        toc[key] = (label, heading.start(), end)
                    body = txt
                    if section:
                        if section in toc:
                            _, start, end = toc[section]
                            body = txt[start:end]
                        else:
                            body = "Раздел отсутствует"
                    titles = [v[0] for v in toc.values()]
                    sections.append(f"═══ SKILL: {fp.stem} ═══\ntotal_chars={len(txt)} "
                                    f"available_sections={titles}\n{body}")
                else:
                    avail = ", ".join(fp.stem for fp in all_files)
                    sections.append(f"Скилл '{raw_q}' не найден. Доступны: {avail}")

    if help_topics:
        try:
            from ..sandbox_worker import SlavikSandboxAPI

            api_cls = SlavikSandboxAPI
            help_lines: list[str] = ["═══ SANDBOX SDK SIGNATURES ═══"]
            for topic in help_topics[:8]:
                ql = topic.lower()
                exact_m: list[str] = []
                name_m: list[str] = []
                doc_m: list[str] = []
                for mname in sorted(dir(api_cls)):
                    if mname.startswith("_"):
                        continue
                    fn = getattr(api_cls, mname, None)
                    if not callable(fn):
                        continue
                    doc = (inspect.getdoc(fn) or "").strip()
                    ml = mname.lower()
                    if ql == ml or ql in ml or ql in doc.lower():
                        try:
                            sig = str(inspect.signature(fn)).replace("(self, ", "(").replace("(self)", "()")
                        except Exception:
                            sig = "(...)"
                        entry = f"{mname}{sig}\n  {doc[:260]}"
                        if ql == ml:
                            exact_m.append(entry)
                        elif ql in ml:
                            name_m.append(entry)
                        else:
                            doc_m.append(entry)
                found_m = exact_m + name_m + doc_m
                if found_m:
                    help_lines.append("\n".join(found_m[:6]))
                else:
                    help_lines.append(f"Метод SDK '{topic}' не найден.")
            sections.append("\n\n".join(help_lines))
        except Exception as e:
            sections.append(f"Не удалось прочитать сигнатуры SDK: {e}")

    from ._shared import MAX_TOOL_OUTPUT_CHARS
    from ..harness import set_call_raw_out

    body = "\n\n".join(sections)
    set_call_raw_out(body)
    if len(body) + 16 <= MAX_TOOL_OUTPUT_CHARS:
        return "truncated=false\n" + body
    header = f"truncated=true total_chars={len(body)} next_offset={MAX_TOOL_OUTPUT_CHARS - 80}\n"
    return header + body[:MAX_TOOL_OUTPUT_CHARS - 80]


# ==============================================================================
# 2. inspect_attachment — Safe host-side document/archive/spreadsheet reader
# ==============================================================================

_MAX_ATTACHMENT_BYTES = 15 * 1024 * 1024
_TEXT_EXTS = {
    ".txt", ".md", ".py", ".js", ".ts", ".tsx", ".jsx", ".json", ".jsonl",
    ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".sh", ".bash", ".bat", ".cmd", ".sql",
    ".html", ".htm", ".css", ".xml", ".log", ".env", ".c", ".cpp", ".h",
    ".rs", ".go", ".java", ".kt", ".swift", ".rb", ".php",
}


def _decode_text_bytes(raw: bytes, *, prefer_oem: bool = False) -> tuple[str, str]:
    """Decode text attachments safely across UTF-8 BOM, UTF-16 BOM, UTF-8, CP1251, CP866, Latin-1."""
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return raw.decode("utf-16"), "utf-16"
        except Exception:
            pass
    if raw.startswith(b"\xef\xbb\xbf"):
        try:
            return raw.decode("utf-8-sig"), "utf-8-sig"
        except Exception:
            pass
    try:
        return raw.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        pass
    # Heuristic for non-UTF-8 Cyrillic Windows files: compare cp866 vs cp1251 Cyrillic/ASCII score.
    if prefer_oem:
        cands = ("cp866", "cp1251", "latin-1")
    else:
        cands = ("cp1251", "cp866", "latin-1")
    best_txt, best_enc, best_score = "", "latin-1", -1
    for enc in cands[:2]:
        try:
            txt = raw.decode(enc)
        except Exception:
            continue
        cyr = sum(1 for ch in txt if "А" <= ch <= "я" or ch in "Ёё")
        box_junk = sum(1 for ch in txt if "\u2500" <= ch <= "\u259f")
        score = cyr * 2 - box_junk * 3
        if score > best_score:
            best_txt, best_enc, best_score = txt, enc, score
    if best_txt:
        return best_txt, best_enc
    return raw.decode("latin-1", errors="replace"), "latin-1"


def _extract_docx_text(raw: bytes, max_chars: int = 6000) -> str:
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        xml_bytes = zf.read("word/document.xml")
    root = ET.fromstring(xml_bytes)
    parts: list[str] = []
    for p in root.iter():
        if p.tag.endswith("}p"):
            txt = "".join(t.text or "" for t in p.iter() if t.tag.endswith("}t"))
            if txt.strip():
                parts.append(txt.strip())
        if sum(len(x) for x in parts) >= max_chars + 400:
            break
    return "\n".join(parts)[:max_chars]


def _extract_xlsx_preview(raw: bytes, max_chars: int = 6000) -> str:
    try:
        import openpyxl  # type: ignore

        wb = openpyxl.load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
        out: list[str] = [f"Листы ({len(wb.sheetnames)}): {', '.join(wb.sheetnames[:12])}"]
        for sname in wb.sheetnames[:4]:
            ws = wb[sname]
            out.append(f"\n--- Лист: {sname} ---")
            rows_n = 0
            for row in ws.iter_rows(values_only=True):
                if rows_n >= 25:
                    out.append("...(показаны первые 25 строк)")
                    break
                vals = ["" if v is None else str(v)[:80] for v in row[:16]]
                if any(vals):
                    out.append(" | ".join(vals))
                    rows_n += 1
        wb.close()
        return "\n".join(out)[:max_chars]
    except Exception:
        # Pure-stdlib XML fallback (lists sheets + sharedStrings preview)
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            names = zf.namelist()
            out = [f"XLSX архив ({len(names)} записей): {', '.join(names[:20])}"]
            if "xl/sharedStrings.xml" in names:
                root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
                strs = ["".join(t.text or "" for t in si.iter() if t.tag.endswith("}t")).strip() for si in root]
                strs = [s for s in strs if s][:80]
                out.append("Текстовые ячейки (preview): " + " | ".join(strs))
            return "\n".join(out)[:max_chars]


def _extract_pdf_preview(raw: bytes, max_chars: int = 6000) -> str:
    try:
        import fitz  # type: ignore

        doc = fitz.open(stream=raw, filetype="pdf")
        out = [f"PDF: {len(doc)} стр."]
        for i, page in enumerate(doc):
            if i >= 10:
                out.append(f"...(показаны первые 10 из {len(doc)} стр.)")
                break
            t = (page.get_text("text") or "").strip()
            if t:
                out.append(f"[Стр. {i + 1}]\n{t[:1800]}")
            if sum(len(x) for x in out) >= max_chars + 400:
                break
        doc.close()
        return "\n\n".join(out)[:max_chars]
    except Exception:
        pass
    try:
        import pypdf  # type: ignore

        reader = pypdf.PdfReader(io.BytesIO(raw))
        out = [f"PDF: {len(reader.pages)} стр."]
        for i, pg in enumerate(reader.pages[:10]):
            t = (pg.extract_text() or "").strip()
            if t:
                out.append(f"[Стр. {i + 1}]\n{t[:1800]}")
        return "\n\n".join(out)[:max_chars]
    except Exception:
        return (
            f"PDF ({len(raw):,} байт): на хосте нет fitz/pypdf для текстового слоя — "
            "при необходимости можно прочитать подробнее в python_repl через fitz/pypdf."
        )


def _slice_text_lines(
    decoded: str,
    *,
    max_chars: int = 6000,
    tail_lines: int = 0,
    offset_line: int = 0,
    grep: str = "",
) -> tuple[str, str]:
    """Pure factual line-slicing / grep over decoded text (1-indexed line numbers `L<n>:`)."""
    lines = decoded.splitlines()
    total_lines = len(lines)
    grep_s = str(grep or "").strip()
    t_lines = max(0, int(tail_lines or 0))
    off_line = max(0, int(offset_line or 0))

    if grep_s:
        try:
            rx = re.compile(grep_s, re.I)
            matched = [(i + 1, ln) for i, ln in enumerate(lines) if rx.search(ln)]
        except re.error:
            low_g = grep_s.lower()
            matched = [(i + 1, ln) for i, ln in enumerate(lines) if low_g in ln.lower()]
        total_matched = len(matched)
        if t_lines > 0:
            matched = matched[-t_lines:]
        elif off_line > 1:
            matched = [(ln_no, ln) for ln_no, ln in matched if ln_no >= off_line]
        out_parts: list[str] = []
        used = 0
        for ln_no, ln in matched:
            entry = f"L{ln_no}: {ln}"
            if used and used + len(entry) + 1 > max_chars:
                break
            out_parts.append(entry[: max(120, max_chars - used)])
            used += len(out_parts[-1]) + 1
        meta = f"grep={grep_s!r}, matched_lines={total_matched}, shown_lines={len(out_parts)}, total_lines={total_lines}"
        return ("\n".join(out_parts) if out_parts else "[совпадений нет]"), meta

    if t_lines > 0:
        start_idx = max(0, total_lines - t_lines)
        selected = [(start_idx + i + 1, lines[start_idx + i]) for i in range(total_lines - start_idx)]
        out_rev: list[str] = []
        used = 0
        for ln_no, ln in reversed(selected):
            entry = f"L{ln_no}: {ln}"
            if used and used + len(entry) + 1 > max_chars:
                break
            out_rev.append(entry[: max(120, max_chars - used)])
            used += len(out_rev[-1]) + 1
        out_parts = list(reversed(out_rev))
        first_ln = int(out_parts[0].split(":", 1)[0][1:]) if out_parts else 0
        last_ln = int(out_parts[-1].split(":", 1)[0][1:]) if out_parts else 0
        meta = f"tail_lines={t_lines}, shown_lines={len(out_parts)} (L{first_ln}..L{last_ln}), total_lines={total_lines}"
        return "\n".join(out_parts), meta

    if off_line > 0:
        start_idx = max(0, min(total_lines, off_line - 1))
        out_parts = []
        used = 0
        for idx in range(start_idx, total_lines):
            entry = f"L{idx + 1}: {lines[idx]}"
            if used and used + len(entry) + 1 > max_chars:
                break
            out_parts.append(entry[: max(120, max_chars - used)])
            used += len(out_parts[-1]) + 1
        first_ln = start_idx + 1 if out_parts else off_line
        last_ln = first_ln + len(out_parts) - 1 if out_parts else first_ln
        meta = f"offset_line={off_line}, shown_lines={len(out_parts)} (L{first_ln}..L{last_ln}), total_lines={total_lines}"
        return "\n".join(out_parts), meta

    return "", ""


def parse_attachment_bytes(
    raw: bytes,
    filename: str = "",
    mime_type: str = "",
    max_chars: int = 6000,
    *,
    tail_lines: int = 0,
    offset_line: int = 0,
    grep: str = "",
) -> str:
    """Pure synchronous parser for attachment bytes (run inside asyncio.to_thread)."""
    fn = (filename or "attachment").strip()
    ext = Path(fn).suffix.lower()
    size_kb = round(len(raw) / 1024.0, 1)
    header = f"📎 Файл: `{fn}` ({size_kb} КБ, mime={mime_type or 'unknown'})"

    if ext == ".apk" or "android.package-archive" in (mime_type or "").lower():
        entries: list[str] = []
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as zf:
                entries = zf.namelist()[:25]
        except Exception:
            pass
        return (
            f"{header}\n⚠️ Это Android APK-пакет (исполняемый установщик). "
            f"Предупреди пользователя о безопасности неофициальных APK.\n"
            f"Содержимое (первые записи): {', '.join(entries)}"
        )

    if ext in (".exe", ".msi", ".dmg", ".deb", ".appimage"):
        return f"{header}\n⚠️ Исполняемый/установочный бинарный файл ({ext}). Не запускается; проверяй источник."

    if ext == ".pdf" or "pdf" in (mime_type or "").lower():
        return f"{header}\n{_extract_pdf_preview(raw, max_chars=max_chars)}"

    if ext == ".docx" or "wordprocessingml" in (mime_type or "").lower():
        try:
            return f"{header}\n{_extract_docx_text(raw, max_chars=max_chars)}"
        except Exception as e:
            return f"{header}\nОшибка разбора DOCX: {e}"

    if ext == ".xlsx" or "spreadsheetml" in (mime_type or "").lower():
        try:
            return f"{header}\n{_extract_xlsx_preview(raw, max_chars=max_chars)}"
        except Exception as e:
            return f"{header}\nОшибка разбора XLSX: {e}"

    if ext in (".csv", ".tsv"):
        decoded = ""
        for enc in ("utf-8-sig", "utf-8", "cp1251", "latin-1"):
            try:
                decoded = raw.decode(enc)
                break
            except Exception:
                continue
        delim = "\t" if ext == ".tsv" else (";" if decoded.count(";") > decoded.count(",") else ",")
        rows = list(csv.reader(io.StringIO(decoded), delimiter=delim))
        lines = [f"{header} | строк: {len(rows)}, колонок: {len(rows[0]) if rows else 0}, разделитель: {delim!r}"]
        for r in rows[:30]:
            lines.append(" | ".join(c[:60] for c in r[:16]))
        if len(rows) > 30:
            lines.append(f"...(ещё {len(rows) - 30} строк)")
        return "\n".join(lines)[:max_chars]

    if ext == ".zip" or "zip" in (mime_type or "").lower():
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as zf:
                infos = zf.infolist()
                lines = [f"{header} | ZIP-архив, файлов: {len(infos)}"]
                for inf in infos[:40]:
                    lines.append(f"  - {inf.filename} ({inf.file_size:,} Б)")
                if len(infos) > 40:
                    lines.append(f"  ...(ещё {len(infos) - 40} файлов)")
                return "\n".join(lines)[:max_chars]
        except Exception as e:
            return f"{header}\nОшибка разбора ZIP: {e}"

    if ext in (".tar", ".gz", ".tgz", ".bz2"):
        try:
            with tarfile.open(fileobj=io.BytesIO(raw), mode="r:*") as tf:
                mems = tf.getmembers()
                lines = [f"{header} | TAR-архив, файлов: {len(mems)}"]
                for m in mems[:40]:
                    lines.append(f"  - {m.name} ({m.size:,} Б)")
                return "\n".join(lines)[:max_chars]
        except Exception as e:
            return f"{header}\nОшибка разбора TAR: {e}"

    if ext in _TEXT_EXTS or (mime_type or "").startswith("text/") or "json" in (mime_type or "").lower():
        decoded, used_enc = _decode_text_bytes(raw, prefer_oem=(ext in (".bat", ".cmd")))
        total_lines = decoded.count("\n") + 1
        script_note = " | script_type=windows_batch, executed=false" if ext in (".bat", ".cmd") else ""
        if int(tail_lines or 0) > 0 or int(offset_line or 0) > 0 or str(grep or "").strip():
            sliced_body, slice_meta = _slice_text_lines(
                decoded, max_chars=max_chars, tail_lines=tail_lines, offset_line=offset_line, grep=grep
            )
            return f"{header} | текст ({used_enc}, {slice_meta}){script_note}\n{sliced_body}"
        body = decoded[:max_chars]
        trunc = f"\n...[обрезано, всего {len(decoded):,} симв. / {total_lines} строк]" if len(decoded) > max_chars else ""
        return f"{header} | текст ({used_enc}, {total_lines} строк){script_note}\n{body}{trunc}"

    # Fallback: check if mostly printable UTF-8 text
    sample = raw[:2048]
    if b"\x00" not in sample:
        try:
            txt = raw.decode("utf-8")
            if int(tail_lines or 0) > 0 or int(offset_line or 0) > 0 or str(grep or "").strip():
                sliced_body, slice_meta = _slice_text_lines(
                    txt, max_chars=max_chars, tail_lines=tail_lines, offset_line=offset_line, grep=grep
                )
                return f"{header} | UTF-8 текст ({slice_meta})\n{sliced_body}"
            return f"{header} | UTF-8 текст ({len(txt)} симв.)\n{txt[:max_chars]}"
        except Exception:
            pass
    return f"{header}\nБинарный файл ({len(raw):,} байт). Для глубокого разбора бинарных/медиа-данных используй python_repl."


async def read_document_range(client, doc, offset: int, length: int) -> bytes:
    """Read one bounded window. Telegram downloads are aligned to 4 KiB."""
    size = int(doc.size)
    if offset < 0 or offset >= size or not 0 < length <= _MAX_ATTACHMENT_BYTES:
        raise ValueError("Недопустимый диапазон документа (до 15 МиБ за вызов)")
    skip = offset % 4096
    want = min(size - offset, length)
    buf = bytearray()
    stream = client.iter_download(doc, offset=offset - skip, file_size=size)
    try:
        async for block in stream:
            buf.extend(block)
            if len(buf) >= want + skip:
                return bytes(buf[skip:skip + want])
    finally:
        await stream.close()
    raise IOError("Telegram вернул неполный диапазон документа")


def _archive_index(head: bytes, tail: bytes, size: int, limit: int) -> str:
    """List directory metadata only. Never unpack, execute or test archived files."""
    import subprocess
    import tempfile

    if not head.startswith((b"7z\xbc\xaf\x27\x1c", b"PK\x03\x04")):
        return ""
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "index"
        with path.open("wb") as f:
            f.write(head)
            f.seek(size - len(tail))
            f.write(tail)
        with tempfile.TemporaryFile() as out:
            proc = subprocess.run(
                ["prlimit", "--as=268435456", "--cpu=4", "--fsize=2097152", "--",
                 "7z", "l", "-ba", "-bd", "-sccUTF-8", str(path)],
                stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.DEVNULL, timeout=6,
                cwd=folder, env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"})
            if proc.returncode:
                return ""
            out.seek(0)
            lines = out.read().decode("utf-8", "replace").strip()
            if not lines:
                return ""
            return lines[:limit] + ("\n[список обрезан]" if len(lines) > limit else "")


async def exec_inspect_attachment(
    ctx: Any,
    *,
    message_id: int = 0,
    max_chars: int = 6000,
    tail_lines: int = 0,
    offset_line: int = 0,
    grep: str = "",
) -> str:
    """Host-level safe attachment inspector for a chat message (zero Docker boot!)."""
    mid = int(message_id or 0)
    if mid <= 0:
        # Auto-pick reply_to_id if caller omitted message_id
        mid = int(getattr(ctx, "reply_to_id", 0) or 0)
    if mid <= 0:
        from ..harness import set_call_ok
        set_call_ok(False)
        return "Укажи message_id сообщения с прикреплённым файлом."
    if ctx.client is None:
        from ..harness import set_call_ok
        set_call_ok(False)
        return "Telegram-клиент недоступен."
    m = await ctx.client.get_messages(ctx.chat_id, ids=mid)
    if not m or not getattr(m, "media", None):
        from ..harness import set_call_ok
        set_call_ok(False)
        return f"В сообщении #{mid} нет прикреплённого файла/медиа."
    doc = getattr(m.media, "document", None)
    fname = ""
    mime = ""
    fsize = 0
    if doc is not None:
        from telethon.tl.types import (
            DocumentAttributeAnimated,
            DocumentAttributeAudio,
            DocumentAttributeSticker,
            DocumentAttributeVideo,
        )
        mime = str(getattr(doc, "mime_type", "") or "")
        mime_low = mime.lower()
        fsize = int(getattr(doc, "size", 0) or 0)
        attrs = getattr(doc, "attributes", None) or ()
        for a in attrs:
            fn = getattr(a, "file_name", None)
            if fn:
                fname = str(fn)
                break
        # Pre-download guard: avoid hanging 30s downloading videos, GIFs, stickers, voices, or raster images
        non_doc_kind = ""
        if getattr(m, "sticker", None) or any(isinstance(a, DocumentAttributeSticker) for a in attrs) or mime_low == "application/x-tgsticker":
            non_doc_kind = "стикер"
        elif getattr(m, "gif", None) or any(isinstance(a, DocumentAttributeAnimated) for a in attrs) or mime_low == "image/gif":
            non_doc_kind = "GIF-анимация"
        elif getattr(m, "video_note", None):
            non_doc_kind = "кружок (video_note)"
        elif getattr(m, "video", None) or any(isinstance(a, DocumentAttributeVideo) for a in attrs) or mime_low.startswith("video/"):
            non_doc_kind = "видео"
        elif getattr(m, "voice", None) or any(isinstance(a, DocumentAttributeAudio) for a in attrs) or mime_low.startswith("audio/"):
            non_doc_kind = "аудио/голосовое"
        elif mime_low in ("image/jpeg", "image/png", "image/webp"):
            non_doc_kind = "изображение"
        if non_doc_kind:
            ctx.verified_msg_ids.add(mid)
            return (
                f"Сообщение #{mid} содержит {non_doc_kind} "
                f"(файл: `{fname or 'media'}`, mime={mime or 'unknown'}, размер={fsize:,} Б), "
                f"а не текстовый/офисный/архивный документ. Скачивание не выполнялось."
            )
    elif getattr(m, "photo", None):
        ctx.verified_msg_ids.add(mid)
        return (
            f"Сообщение #{mid} содержит фотографию (не документ). "
            "Для осмотра картинок доступен chat_inspect_image(message_id=...)."
        )
    if 4096 < fsize <= 4 * 1024**3 and (fname.lower().endswith(".7z") or
            (fsize > _MAX_ATTACHMENT_BYTES and fname.lower().endswith(".zip"))):
        try:
            async with asyncio.timeout(35):
                head = await read_document_range(ctx.client, doc, 0, 4096)
                tail = await read_document_range(ctx.client, doc, max(0, fsize - 1024**2), 1024**2)
                index = await asyncio.to_thread(_archive_index, head, tail, fsize, min(32000, max(500, max_chars)))
                if index:
                    return f"Архив #{mid}, {fsize} байт. Прочитан каталог по краям файла. Содержимое файлов и безопасность не проверены.\n{index}"
        except Exception as exc:
            log.debug("Archive directory unavailable: %s", type(exc).__name__)
    if fsize > _MAX_ATTACHMENT_BYTES:
        from ..harness import record_call_effect
        record_call_effect("status", "partial")
        return (
            f"📎 Файл `{fname or 'document'}` в #{mid} слишком большой ({fsize / 1_048_576:.1f} МБ, лимит хоста 15 МБ). "
            f"Размер {fsize} байт. В python_repl доступен download_chat_media({mid}, offset=0, length=1048576) для чтения частями."
        )
    from ..media_cache import download_media_cached
    raw = await download_media_cached(ctx.client, m, chat_id=int(ctx.chat_id), msg_id=mid, timeout=30.0)
    if not raw:
        from ..harness import record_call_effect, set_call_ok
        set_call_ok(False)
        record_call_effect("status", "failed")
        return f"Не удалось скачать вложение из сообщения #{mid} (таймаут или обрыв загрузки)."
    if isinstance(raw, (bytearray, memoryview)):
        raw = bytes(raw)
    ctx.verified_msg_ids.add(mid)
    lim = max(500, min(14000, int(max_chars or 6000)))
    parsed = await asyncio.to_thread(
        parse_attachment_bytes,
        raw,
        fname,
        mime,
        lim,
        tail_lines=int(tail_lines or 0),
        offset_line=int(offset_line or 0),
        grep=str(grep or ""),
    )
    # Opportunistically index compact 1-line preview of small text files into messages.media_desc for future chat_search
    if (
        getattr(ctx, "db", None) is not None
        and fname
        and len(raw) <= 262_144
        and (Path(fname).suffix.lower() in _TEXT_EXTS or (mime or "").startswith("text/"))
    ):
        try:
            existing_row = await ctx.db.get_message_by_id(ctx.chat_id, mid)
            cur_md = str((existing_row or {}).get("media_desc") or "").strip()
            _is_bare_file_stub = (not cur_md) or (cur_md.lower().startswith("файл:") and " | " not in cur_md)
            if existing_row and _is_bare_file_stub:
                dec_prev, _ = _decode_text_bytes(raw[:4096], prefer_oem=(Path(fname).suffix.lower() in (".bat", ".cmd")))
                first_ln = next((ln.strip() for ln in dec_prev.splitlines() if ln.strip()), "")
                if first_ln:
                    sz_kb = f"{len(raw) / 1024.0:.1f} КБ" if len(raw) >= 1024 else f"{len(raw)} Б"
                    enriched_md = f"файл: {fname} ({sz_kb}) | {first_ln[:140]}"[:300]
                    await ctx.db.save_message(
                        chat_id=ctx.chat_id,
                        msg_id=mid,
                        sender_id=int(existing_row.get("sender_id") or 0),
                        sender_name=str(existing_row.get("sender_name") or ""),
                        sender_username=str(existing_row.get("sender_username") or ""),
                        reply_to_msg_id=existing_row.get("reply_to_msg_id"),
                        text=str(existing_row.get("text") or ""),
                        media_type=str(existing_row.get("media_type") or f"файл:{mime or 'text/plain'}"),
                        media_desc=enriched_md,
                        is_bot=bool(existing_row.get("is_bot")),
                        ts=float(existing_row.get("ts") or 0.0) or None,
                        thread_id=int(existing_row.get("thread_id") or 0),
                        prune=False,
                    )
        except Exception:
            pass
    is_pdf = Path(fname or "").suffix.lower() == ".pdf" or "pdf" in (mime or "").lower() or raw[:4] == b"%PDF"
    if is_pdf and ctx.llm is not None and hasattr(ctx.llm, "describe_file"):
        # Check if local PDF text extraction yielded little/no text (scanned PDF, slide/chart deck, or missing fitz/pypdf)
        lines_p = parsed.splitlines()
        body_after_hdr = "\n".join(lines_p[2:]).strip() if len(lines_p) > 2 else ""
        m_pgs = re.search(r"(?:страниц|pages?)\D{0,6}(\d+)", lines_p[0] if lines_p else "", re.I)
        n_pgs = max(1, int(m_pgs.group(1))) if m_pgs else 1
        needs_vlm_pdf = (
            len(body_after_hdr) < 80
            or (n_pgs >= 3 and (len(body_after_hdr) / float(n_pgs)) < 60.0)
            or "на хосте нет fitz/pypdf" in parsed
        )
        _att_nsfw = bool((getattr(ctx, "chat", None) or {}).get("allow_nsfw", 0))
        if needs_vlm_pdf and (
            getattr(getattr(ctx.llm, "settings", None), "openrouter_api_key", "")
            or _att_nsfw
        ):
            try:
                pdf_ai = await ctx.llm.describe_file(
                    raw,
                    filename=fname or "document.pdf",
                    mime_type="application/pdf",
                    allow_nsfw=_att_nsfw,
                )
                if pdf_ai.get("ok") and pdf_ai.get("text"):
                    hdr = lines_p[0] if lines_p else f"📎 Файл: `{fname or 'document.pdf'}`"
                    eng = str(pdf_ai.get("engine") or "openrouter/meta/muse-ember")
                    return f"{hdr}\n[Нативный PDF-анализ ({eng})]\n{pdf_ai['text']}"[:lim]
            except Exception as e:
                log.debug("read_attachment native PDF fallback failed: %s", e)
    return parsed


# ==============================================================================
# 3. chat_sql — Isolated Read-Only Analytical SQL over current chat_messages
# ==============================================================================

_CHAT_SQL_CACHE: dict[tuple[str, int, int], tuple[float, int, int, sqlite3.Connection, threading.Lock]] = {}
_CHAT_SQL_LOCK = threading.Lock()
_CHAT_SQL_FORBIDDEN_RE = re.compile(
    r"\b(?:INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|REPLACE|ATTACH|DETACH|PRAGMA|VACUUM|REINDEX|TRIGGER|LOAD_EXTENSION)\b",
    re.I,
)
_CHAT_SQL_ALLOWED_ACTIONS = {
    sqlite3.SQLITE_SELECT,
    sqlite3.SQLITE_READ,
    sqlite3.SQLITE_FUNCTION,
}
_CHAT_SQL_BLOCKED_FUNCS = {
    "load_extension", "randomblob", "zeroblob", "sqlite_version", "sqlite_source_id",
}


def _sql_authorizer(action: int, arg1: Optional[str], arg2: Optional[str], db_name: Optional[str], trigger_name: Optional[str]) -> int:
    if action not in _CHAT_SQL_ALLOWED_ACTIONS:
        return sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_READ:
        tbl = (arg1 or "").lower()
        # Allow reading ONLY chat_messages (and SQLite internal CTE/subquery ephemeral tables which pass arg1='' or None)
        if tbl and tbl != "chat_messages":
            return sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_FUNCTION:
        fn = (arg2 or "").lower()
        if fn in _CHAT_SQL_BLOCKED_FUNCS:
            return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


def _build_isolated_chat_memdb(db_path: Path, chat_id: int, dataset_id: int = 0) -> tuple[sqlite3.Connection, int]:
    """Load ONLY this chat's messages into an isolated in-memory SQLite DB (`chat_messages` table only!).
    Cryptographically prevents access to any other chat, settings, memory, or host tables."""
    src = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=5.0)
    try:
        src.row_factory = sqlite3.Row
        if dataset_id:
            rows = src.execute("""SELECT r.* FROM analysis_rows r JOIN analysis_jobs j ON j.id=r.job_id
                WHERE j.chat_id=? AND j.id=? ORDER BY r.msg_id""", (chat_id,dataset_id)).fetchall()
        else:
            rows = src.execute(
                """SELECT msg_id, ts, sender_id, sender_name, sender_username,
                          reply_to_msg_id, text, media_type, media_desc, is_bot, thread_id
                   FROM messages WHERE chat_id = ? ORDER BY msg_id ASC""",
                (int(chat_id),),
            ).fetchall()
    finally:
        src.close()

    mem = sqlite3.connect(":memory:", check_same_thread=False)
    mem.row_factory = sqlite3.Row
    mem.create_function("lower", 1, lambda s: s.lower() if isinstance(s, str) else s)
    mem.create_function("word_count", 1, lambda s: len(str(s or "").split()))
    mem.create_function("char_len", 1, lambda s: len(str(s or "")))

    def _sql_regexp(pattern: Any, value: Any) -> int:
        if pattern is None or value is None:
            return 0
        try:
            return 1 if re.search(str(pattern), str(value), flags=re.IGNORECASE | re.UNICODE) else 0
        except re.error:
            return 0

    mem.create_function("regexp", 2, _sql_regexp)
    mem.execute(
        """CREATE TABLE chat_messages (
            msg_id INTEGER PRIMARY KEY,
            ts REAL NOT NULL,
            date_local TEXT NOT NULL,
            hour_local INTEGER NOT NULL,
            sender_id INTEGER NOT NULL,
            sender_name TEXT NOT NULL,
            sender_username TEXT NOT NULL,
            reply_to_msg_id INTEGER,
            text TEXT NOT NULL,
            media_type TEXT NOT NULL,
            media_desc TEXT NOT NULL,
            is_bot INTEGER NOT NULL,
            is_tg_bot INTEGER NOT NULL,
            thread_id INTEGER NOT NULL
        )"""
    )
    batch = []
    for r in rows:
        rts = float(r["ts"] or 0.0)
        dt_l = datetime.fromtimestamp(rts, TZ_LOCAL)
        sun = str(r["sender_username"] or "")
        is_own = int(bool(r["is_bot"]))
        is_tgb = int(bool(sun.lower().endswith("bot")) and not is_own)
        batch.append((
            int(r["msg_id"]),
            rts,
            dt_l.strftime("%Y-%m-%d %H:%M"),
            int(dt_l.hour),
            int(r["sender_id"] or 0),
            str(r["sender_name"] or ""),
            sun,
            r["reply_to_msg_id"],
            str(r["text"] or ""),
            str(r["media_type"] or ""),
            str(r["media_desc"] or ""),
            is_own,
            is_tgb,
            int(r["thread_id"] or 0),
        ))
    if batch:
        mem.executemany(
            "INSERT INTO chat_messages VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            batch,
        )
    if dataset_id:
        mem.execute("ALTER TABLE chat_messages ADD COLUMN score REAL")
        mem.execute("ALTER TABLE chat_messages ADD COLUMN label TEXT")
        mem.executemany("UPDATE chat_messages SET score=?,label=? WHERE msg_id=?",
                        [(r["score"],r["label"],r["msg_id"]) for r in rows])
    mem.execute("CREATE INDEX idx_cm_ts ON chat_messages(ts)")
    mem.execute("CREATE INDEX idx_cm_sender ON chat_messages(sender_id)")
    mem.execute("CREATE INDEX idx_cm_reply ON chat_messages(reply_to_msg_id)")
    mem.commit()
    mem.execute("PRAGMA query_only = ON")
    mem.set_authorizer(_sql_authorizer)
    return mem, len(batch)


def run_chat_sql_sync(
    db_path: Path,
    chat_id: int,
    sql: str,
    *,
    params: Optional[Sequence[Any]] = None,
    limit: int = 200,
    max_limit: int = 500,
    timeout_ms: int = 180,
    dataset_id: int = 0,
) -> dict[str, Any]:
    """Execute a strictly isolated read-only SQL SELECT on `chat_messages` of `chat_id`."""
    q = (sql or "").strip().rstrip(";").strip()
    if not q:
        return {"ok": False, "error": "Пустой SQL-запрос."}
    if ";" in q:
        return {"ok": False, "error": "Запрещены множественные SQL-инструкции (;)."}
    q_up = q.lstrip("(").upper()
    if not (q_up.startswith("SELECT") or q_up.startswith("WITH")):
        return {"ok": False, "error": "Разрешены только SELECT / WITH SELECT запросы."}
    if _CHAT_SQL_FORBIDDEN_RE.search(q):
        return {"ok": False, "error": "Обнаружена запрещённая SQL-операция (разрешён только read-only SELECT)."}

    t0 = time.monotonic()
    # Check freshness signature (count, max_msg_id) from RO DB in <1ms
    key = (str(db_path.resolve()), int(chat_id), dataset_id)
    src_ro = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=5.0)
    try:
        if dataset_id:
            sig_row = src_ro.execute("""SELECT count(*),max(msg_id),min(msg_id),min(ts),max(ts)
                FROM analysis_rows WHERE job_id=? AND job_id IN (SELECT id FROM analysis_jobs WHERE chat_id=?)""",
                (dataset_id,chat_id)).fetchone()
        else:
            sig_row = src_ro.execute(
                "SELECT COUNT(*) AS c, COALESCE(MAX(msg_id), 0) AS mx, COALESCE(MIN(msg_id), 0) AS mn, "
                "COALESCE(MIN(ts), 0.0) AS mts, COALESCE(MAX(ts), 0.0) AS xts FROM messages WHERE chat_id = ?",
                (int(chat_id),),
            ).fetchone()
        cur_cnt = int(sig_row[0] or 0) if sig_row else 0
        cur_max = int(sig_row[1] or 0) if sig_row else 0
        cur_min = int(sig_row[2] or 0) if sig_row else 0
        _min_ts_v = float(sig_row[3] or 0.0) if sig_row else 0.0
        _max_ts_v = float(sig_row[4] or 0.0) if sig_row else 0.0
        db_span_utc5 = (
            f"{datetime.fromtimestamp(_min_ts_v, TZ_LOCAL).strftime('%Y-%m-%d %H:%M')} .. "
            f"{datetime.fromtimestamp(_max_ts_v, TZ_LOCAL).strftime('%Y-%m-%d %H:%M')} UTC+5"
            if (_min_ts_v > 0 and _max_ts_v > 0)
            else "пусто"
        )
    finally:
        src_ro.close()

    now_m = time.monotonic()
    evicted_conns: list[tuple[sqlite3.Connection, threading.Lock]] = []
    if dataset_id:
        # Private, mutable analysis data must never survive in the process-wide SQL cache.
        mem, _ = _build_isolated_chat_memdb(db_path, chat_id, dataset_id)
        entry_lock = threading.Lock()
    else:
        def _delta_append_memdb(mem_conn: sqlite3.Connection, old_max: int) -> bool:
            """Append only newly arrived messages (msg_id > old_max) into cached :memory: DB in ~1-2ms instead of full rebuild."""
            src_d = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=5.0)
            src_d.row_factory = sqlite3.Row
            try:
                delta_rows = src_d.execute(
                    """SELECT msg_id, ts, sender_id, sender_name, sender_username, reply_to_msg_id,
                              text, media_type, media_desc, is_bot, thread_id
                       FROM messages WHERE chat_id = ? AND msg_id > ? ORDER BY msg_id ASC""",
                    (int(chat_id), int(old_max)),
                ).fetchall()
            finally:
                src_d.close()
            if not delta_rows:
                return True
            d_batch = []
            for r in delta_rows:
                rts = float(r["ts"] or 0.0)
                dt_l = datetime.fromtimestamp(rts, TZ_LOCAL)
                sun = str(r["sender_username"] or "")
                is_own = int(bool(r["is_bot"]))
                is_tgb = int(bool(sun.lower().endswith("bot")) and not is_own)
                d_batch.append((
                    int(r["msg_id"]), rts, dt_l.strftime("%Y-%m-%d %H:%M"), int(dt_l.hour),
                    int(r["sender_id"] or 0), str(r["sender_name"] or ""), sun, r["reply_to_msg_id"],
                    str(r["text"] or ""), str(r["media_type"] or ""), str(r["media_desc"] or ""),
                    is_own, is_tgb, int(r["thread_id"] or 0),
                ))
            mem_conn.set_authorizer(None)
            try:
                mem_conn.execute("PRAGMA query_only = OFF")
                mem_conn.executemany("INSERT OR REPLACE INTO chat_messages VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", d_batch)
                mem_conn.commit()
            finally:
                mem_conn.execute("PRAGMA query_only = ON")
                mem_conn.set_authorizer(_sql_authorizer)
            return True

        with _CHAT_SQL_LOCK:
            cached = _CHAT_SQL_CACHE.get(key)
            if cached and cached[1] == cur_cnt and cached[2] == cur_max and (now_m - cached[0]) < 120.0:
                mem, entry_lock = cached[3], cached[4]
            elif (
                cached
                and cur_cnt >= cached[1]
                and cur_max > cached[2]
                and (cur_cnt - cached[1]) <= 500
                and (now_m - cached[0]) < 600.0
            ):
                mem, entry_lock = cached[3], cached[4]
                try:
                    with entry_lock:
                        _delta_append_memdb(mem, int(cached[2]))
                    _CHAT_SQL_CACHE[key] = (now_m, cur_cnt, cur_max, mem, entry_lock)
                except Exception:
                    evicted_conns.append((mem, entry_lock))
                    mem, _ = _build_isolated_chat_memdb(db_path, chat_id, dataset_id)
                    entry_lock = threading.Lock()
                    _CHAT_SQL_CACHE[key] = (now_m, cur_cnt, cur_max, mem, entry_lock)
            else:
                if cached:
                    evicted_conns.append((cached[3], cached[4]))
                if len(_CHAT_SQL_CACHE) >= 8:
                    old_k = next(iter(_CHAT_SQL_CACHE))
                    old_entry = _CHAT_SQL_CACHE.pop(old_k, None)
                    if old_entry and old_entry is not cached:
                        evicted_conns.append((old_entry[3], old_entry[4]))
                mem, _ = _build_isolated_chat_memdb(db_path, chat_id, dataset_id)
                entry_lock = threading.Lock()
                _CHAT_SQL_CACHE[key] = (now_m, cur_cnt, cur_max, mem, entry_lock)

    for old_mem, old_lock in evicted_conns:
        with old_lock:
            try:
                old_mem.close()
            except Exception:
                pass

    lim_cap = max(1, min(2000, int(max_limit or 500)))
    lim = max(1, min(lim_cap, int(limit or 200)))
    with entry_lock:
        deadline = time.monotonic() + max(0.05, float(timeout_ms) / 1000.0)
        aborted = {"flag": False}

        def _progress() -> int:
            if time.monotonic() > deadline:
                aborted["flag"] = True
                return 1
            return 0

        mem.set_progress_handler(_progress, 4000)
        try:
            cur = mem.execute(q, list(params or ()))
            cols = [d[0] for d in (cur.description or ())]
            fetched = cur.fetchmany(lim + 1)
            truncated = len(fetched) > lim
            rows_out = [dict(zip(cols, list(r))) for r in fetched[:lim]]
            elapsed_ms = int((time.monotonic() - t0) * 1000)
            return {
                "ok": True,
                "chat_id": int(chat_id),
                "total_local_messages": cur_cnt,
                "min_msg_id": cur_min,
                "max_msg_id": cur_max,
                "db_span_utc5": db_span_utc5,
                "columns": cols,
                "row_count": len(rows_out),
                "truncated": truncated,
                "elapsed_ms": elapsed_ms,
                "rows": rows_out,
            }
        except sqlite3.OperationalError as oe:
            if aborted["flag"] or "interrupted" in str(oe).lower():
                return {"ok": False, "error": f"SQL-запрос прерван по таймауту ({timeout_ms}мс) — упрости запрос."}
            err_s = str(oe)
            hint = ""
            if "no such column" in err_s.lower():
                hint = (
                    " | Доступные колонки chat_messages: msg_id, ts, date_local, hour_local, sender_id, "
                    "sender_name, sender_username, reply_to_msg_id, text, media_type, media_desc, is_bot, is_tg_bot, thread_id "
                    "(функции: lower(text), text REGEXP '...', word_count(text), char_len(text))."
                )
            return {"ok": False, "error": f"SQL ошибка: {err_s}{hint}"}
        except sqlite3.DatabaseError as de:
            return {"ok": False, "error": f"SQL отклонён защитой: {de}"}
        finally:
            try:
                mem.set_progress_handler(None, 0)
                if dataset_id:
                    mem.close()
            except Exception:
                pass


async def exec_chat_sql(
    db_path: Path,
    chat_id: int,
    sql: str,
    *,
    params: Optional[Sequence[Any]] = None,
    limit: int = 200,
    max_limit: int = 500,
) -> dict[str, Any]:
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(
                run_chat_sql_sync, Path(db_path), int(chat_id), sql, params=params, limit=limit, max_limit=max_limit
            ),
            timeout=12.0,
        )
    except asyncio.TimeoutError:
        return {"ok": False, "error": "SQL-запрос превысил таймаут (12с) — сузь выборку по дате или LIMIT."}


# ==============================================================================
# 4. live_quote — Deterministic Real-Time FX / Crypto / Weather / Time Oracle
# ==============================================================================

_QUOTE_CACHE: dict[str, tuple[float, Any]] = {}
_CRYPTO_TICKERS = {
    "BTC", "ETH", "TON", "SOL", "BNB", "XRP", "DOGE", "ADA", "LTC", "TRX", "AVAX", "DOT", "MATIC", "LINK", "USDT", "USDC",
}
_COINGECKO_IDS = {
    "BTC": "bitcoin", "ETH": "ethereum", "TON": "the-open-network", "SOL": "solana",
    "BNB": "binancecoin", "XRP": "ripple", "DOGE": "dogecoin", "USDT": "tether",
}


def _cache_get(key: str, ttl: float = 45.0) -> Any:
    it = _QUOTE_CACHE.get(key)
    if it and (time.monotonic() - it[0]) < ttl:
        return it[1]
    return None


def _cache_set(key: str, val: Any) -> Any:
    if len(_QUOTE_CACHE) > 128:
        _QUOTE_CACHE.pop(next(iter(_QUOTE_CACHE)), None)
    _QUOTE_CACHE[key] = (time.monotonic(), val)
    return val


async def _fetch_fx_rates(http: httpx.AsyncClient, base: str) -> tuple[dict[str, float], str]:
    base_u = base.upper()
    ck = f"fx:{base_u}"
    hit = _cache_get(ck, ttl=60.0)
    if hit is not None:
        return hit
    try:
        r = await http.get(f"https://open.er-api.com/v6/latest/{base_u}", timeout=6.0)
        if r.status_code == 200:
            data = r.json()
            rates = data.get("rates") or {}
            if rates:
                return _cache_set(ck, (rates, f"open.er-api.com ({data.get('time_last_update_utc', '')})"))
    except Exception:
        pass
    try:
        r2 = await http.get(f"https://api.frankfurter.app/latest?from={base_u}", timeout=6.0)
        if r2.status_code == 200:
            data2 = r2.json()
            rates2 = data2.get("rates") or {}
            if rates2:
                rates2[base_u] = 1.0
                return _cache_set(ck, (rates2, f"frankfurter.app ({data2.get('date', '')})"))
    except Exception:
        pass
    return {}, ""


async def _fetch_crypto_quote(http: httpx.AsyncClient, base: str, quote: str, history_days: int = 0) -> dict[str, Any]:
    b = base.upper()
    q = quote.upper()
    pair = f"{b}{'USDT' if q == 'USD' else q}"
    ck = f"crypto:{b}/{q}:{history_days}"
    hit = _cache_get(ck, ttl=30.0)
    if hit is not None:
        return hit
    price: Optional[float] = None
    change_24h: Optional[float] = None
    source = ""
    history: list[dict[str, Any]] = []

    # 1. Binance spot ticker (fast, exact live price + 24h change)
    try:
        bin_sym = f"{b}USDT"
        r = await http.get(f"https://api.binance.com/api/v3/ticker/24hr?symbol={bin_sym}", timeout=6.0)
        if r.status_code == 200:
            d = r.json()
            usd_p = float(d["lastPrice"])
            change_24h = round(float(d.get("priceChangePercent") or 0.0), 2)
            source = "Binance Spot API"
            if q in ("USD", "USDT"):
                price = usd_p
            else:
                fx_map, _ = await _fetch_fx_rates(http, "USD")
                if q in fx_map:
                    price = usd_p * float(fx_map[q])
            if history_days > 0:
                lim = max(2, min(30, int(history_days)))
                rk = await http.get(
                    f"https://api.binance.com/api/v3/klines?symbol={bin_sym}&interval=1d&limit={lim}",
                    timeout=6.0,
                )
                if rk.status_code == 200:
                    fx_mult = 1.0 if q in ("USD", "USDT") else float((await _fetch_fx_rates(http, "USD"))[0].get(q, 1.0))
                    for kl in rk.json():
                        dt_s = datetime.fromtimestamp(int(kl[0]) / 1000.0, timezone.utc).strftime("%Y-%m-%d")
                        history.append({"date": dt_s, "close": round(float(kl[4]) * fx_mult, 4)})
    except Exception:
        pass

    # 2. CoinGecko fallback
    if price is None and b in _COINGECKO_IDS:
        try:
            cg_id = _COINGECKO_IDS[b]
            vs = q.lower()
            r2 = await http.get(
                f"https://api.coingecko.com/api/v3/simple/price?ids={cg_id}&vs_currencies={vs}&include_24hr_change=true",
                timeout=6.0,
            )
            if r2.status_code == 200:
                d2 = (r2.json() or {}).get(cg_id) or {}
                if vs in d2:
                    price = float(d2[vs])
                    if f"{vs}_24h_change" in d2:
                        change_24h = round(float(d2[f"{vs}_24h_change"]), 2)
                    source = "CoinGecko API"
        except Exception:
            pass

    if price is None:
        return {"symbol": f"{b}/{q}", "ok": False, "error": f"Не удалось получить котировку {pair}"}
    out = {
        "symbol": f"{b}/{q}",
        "ok": True,
        "price": round(price, 4 if price < 10 else 2),
        "change_24h_pct": change_24h,
        "source": source,
    }
    if history:
        out["history"] = history
    return _cache_set(ck, out)


async def _fetch_weather(http: httpx.AsyncClient, city: str) -> dict[str, Any]:
    ck = f"weather:{city.strip().lower()}"
    hit = _cache_get(ck, ttl=300.0)
    if hit is not None:
        return hit
    try:
        rg = await http.get(
            "https://geocoding-api.open-meteo.com/v1/search",
            params={"name": city.strip(), "count": 1, "language": "ru", "format": "json"},
            timeout=6.0,
        )
        rg.raise_for_status()
        res = (rg.json().get("results") or [])
        if not res:
            return {"ok": False, "city": city, "error": "Город не найден"}
        loc = res[0]
        rw = await http.get(
            "https://api.open-meteo.com/v1/forecast",
            params={
                "latitude": loc["latitude"],
                "longitude": loc["longitude"],
                "current": "temperature_2m,apparent_temperature,relative_humidity_2m,wind_speed_10m,precipitation",
                "daily": "temperature_2m_max,temperature_2m_min,precipitation_sum",
                "timezone": "auto",
                "forecast_days": 3,
            },
            timeout=6.0,
        )
        rw.raise_for_status()
        wd = rw.json()
        return _cache_set(ck, {
            "ok": True,
            "city": f"{loc.get('name', city)}, {loc.get('country', '')}".strip(", "),
            "timezone": wd.get("timezone", ""),
            "current": wd.get("current") or {},
            "daily_3d": wd.get("daily") or {},
            "source": "Open-Meteo Live API",
        })
    except Exception as e:
        return {"ok": False, "city": city, "error": str(e)[:160]}


async def exec_live_quote(
    *,
    symbols: Optional[Sequence[str]] = None,
    history_days: int = 0,
    weather_city: str = "",
    timezone_name: str = "",
    http_client: Optional[httpx.AsyncClient] = None,
) -> dict[str, Any]:
    """Deterministic real-time oracle for FX, Crypto, Weather, and IANA Timezones (zero search-snippet staleness!)."""
    now_utc = datetime.now(timezone.utc)
    result: dict[str, Any] = {
        "ok": True,
        "as_of_utc": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "as_of_local_utc5": now_utc.astimezone(TZ_LOCAL).strftime("%Y-%m-%d %H:%M UTC+5"),
    }
    own_client = http_client is None
    client = http_client or httpx.AsyncClient(follow_redirects=True)
    try:
        syms = [str(s or "").strip().upper().replace("-", "/").replace(" ", "/") for s in (symbols or ()) if str(s or "").strip()]
        if syms:
            async def _resolve_sym(raw_s: str) -> dict[str, Any]:
                if "/" in raw_s:
                    base, quote = [p.strip() for p in raw_s.split("/", 1)]
                elif raw_s in _CRYPTO_TICKERS:
                    base, quote = raw_s, "USD"
                elif len(raw_s) == 6 and raw_s.isalpha():
                    base, quote = raw_s[:3], raw_s[3:]
                else:
                    base, quote = raw_s, "USD"
                if base in {"XAU","XAG","XPT","XPD"}:
                    import math
                    url="https://api.gold-api.com/price/"+base
                    response=await client.get(url,timeout=6.0)
                    response.raise_for_status()
                    point=response.json()
                    price=float(point["price"])
                    if (point.get("symbol")!=base or point.get("currency","USD")!="USD"
                            or not math.isfinite(price) or price<=0 or not point.get("updatedAt")):
                        raise ValueError("invalid metal quote")
                    source=url
                    if quote!="USD":
                        fx,provider=await _fetch_fx_rates(client,"USD")
                        price*=float(fx[quote])
                        source+=" + "+provider
                    return dict(ok=True,symbol=base+"/"+quote,price=round(price,4),
                                per_gram=round(price/31.1034768,5),unit="troy oz",source=source,
                                metal_timestamp=point["updatedAt"],history_available=False)
                if base in _CRYPTO_TICKERS:
                    return await _fetch_crypto_quote(client, base, quote, history_days=history_days)
                rates, src = await _fetch_fx_rates(client, base)
                if quote in rates:
                    val = float(rates[quote])
                    item: dict[str, Any] = {
                        "symbol": f"{base}/{quote}",
                        "ok": True,
                        "price": round(val, 4 if val < 10 else 2),
                        "source": src,
                    }
                    if history_days > 0:
                        try:
                            d_to = now_utc.strftime("%Y-%m-%d")
                            d_from = (now_utc - timedelta(days=max(2, min(30, int(history_days))))).strftime("%Y-%m-%d")
                            rh = await client.get(
                                f"https://api.frankfurter.app/{d_from}..{d_to}?from={base}&to={quote}",
                                timeout=6.0,
                            )
                            if rh.status_code == 200:
                                rmap = rh.json().get("rates") or {}
                                item["history"] = [
                                    {"date": d_k, "close": round(float(v.get(quote, 0.0)), 4)}
                                    for d_k, v in sorted(rmap.items())
                                    if quote in v
                                ]
                        except Exception:
                            pass
                    return item
                return {"symbol": f"{base}/{quote}", "ok": False, "error": f"Курс {base}/{quote} не найден"}

            async def one(symbol):
                try:
                    quote = await _resolve_sym(symbol)
                except (httpx.HTTPError, ValueError, TypeError, KeyError) as exc:
                    quote = {"ok": False, "error": type(exc).__name__}
                quote["requested"] = symbol
                quote.setdefault("source", None)
                return quote

            result["quotes"] = list(await asyncio.gather(*(one(s) for s in syms[:10])))
            for symbol in syms[10:]:
                result["quotes"].append({"requested": symbol, "ok": False, "error": "max 10 symbols per call"})

        if weather_city and weather_city.strip():
            result["weather"] = await _fetch_weather(client, weather_city.strip())

        if timezone_name and timezone_name.strip():
            tz_s = timezone_name.strip()
            try:
                zi = ZoneInfo(tz_s)
                loc_dt = now_utc.astimezone(zi)
                result["time"] = {
                    "ok": True,
                    "timezone": tz_s,
                    "iso": loc_dt.isoformat(),
                    "formatted": loc_dt.strftime("%Y-%m-%d %H:%M:%S %Z"),
                }
            except Exception as ze:
                result["time"] = {"ok": False, "timezone": tz_s, "error": f"Неизвестная таймзона: {ze}"}
    finally:
        if own_client:
            await client.aclose()
    parts = result.get("quotes", []) + [result[k] for k in ("weather", "time") if k in result]
    success = sum(bool(part.get("ok")) for part in parts)
    result["ok"] = bool(parts) and success == len(parts)
    result["partial"] = 0 < success < len(parts)
    return result


# ==============================================================================
# 5. telegram_poll — Native Telegram Poll & Quiz Primitive
# ==============================================================================


async def exec_telegram_poll(
    ctx: Any,
    *,
    action: str = "",
    question: str = "",
    options: Sequence[str] = (),
    is_quiz: bool = False,
    correct_option_id: int = 0,
    explanation: str = "",
    is_anonymous: bool = True,
    multiple_answers: bool = False,
    message_id: int = 0,
    vote_options: Any = None,
    record_fn: Any = None,
) -> str:
    """Create a native Telegram Poll/Quiz (`create`), vote in an existing poll (`vote`), retract vote (`retract`), or list active polls (`list`)."""
    act = (action or "").strip().lower()
    if not act:
        if vote_options is not None or (int(message_id or 0) > 0 and not (question or "").strip()):
            act = "vote"
        else:
            act = "create"

    async def _load_chat_polls(limit_p: int = 10) -> Optional[list[dict[str, Any]]]:
        db_obj = getattr(ctx, "db", None)
        if db_obj is None:
            return None
        if hasattr(db_obj, "list_active_polls"):
            return list(await db_obj.list_active_polls(int(ctx.chat_id), limit=limit_p) or [])
        if hasattr(db_obj, "list_recent_chat_polls"):
            return list(await db_obj.list_recent_chat_polls(int(ctx.chat_id), limit=limit_p, max_age_sec=604800.0) or [])
        return None

    async def _persist_poll_updates(upd_res: Any, mid_v: int) -> None:
        db_obj = getattr(ctx, "db", None)
        if db_obj is None or not hasattr(db_obj, "upsert_chat_poll"):
            return
        try:
            from ..context_enrichment import extract_poll_update_snapshot

            for u_item in (getattr(upd_res, "updates", None) or [upd_res]):
                pid_u = str(getattr(u_item, "poll_id", "") or "")
                if not pid_u or (getattr(u_item, "results", None) is None and getattr(u_item, "poll", None) is None):
                    continue
                prev_p = await db_obj.get_chat_poll_by_id(pid_u) if hasattr(db_obj, "get_chat_poll_by_id") else None
                up_snap = extract_poll_update_snapshot(u_item, prev=prev_p)
                if up_snap:
                    await db_obj.upsert_chat_poll(chat_id=int(ctx.chat_id), msg_id=mid_v, **up_snap)
        except Exception as pe:
            log.debug("Failed to persist poll update chat=%s msg=%s: %s", ctx.chat_id, mid_v, pe)

    if act == "list":
        polls = await _load_chat_polls(limit_p=10)
        if polls is None:
            return "Список опросов недоступен."
        if not polls:
            return "Активных опросов в этом чате в базе нет."
        out_l = []
        for pl in polls:
            st = " [закрыт]" if pl.get("closed") else ""
            opts_s = ", ".join(
                f"[{i}] «{o.get('text', '')}» ({int(o.get('voters') or 0)})"
                for i, o in enumerate(pl.get("options") or [])
            )
            out_l.append(f"• #{pl.get('msg_id', 0)}{st} «{pl.get('question', '')}»: {opts_s}")
        return "Опросы в этом чате:\n" + "\n".join(out_l)

    if act in ("vote", "retract"):
        if ctx.client is None:
            return "Telegram-клиент недоступен."
        import base64 as _b64
        from telethon.tl.functions.messages import SendVoteRequest
        from telethon.tl.types import MessageMediaPoll

        def _ans_text(raw_t: Any) -> str:
            return str(getattr(raw_t, "text", raw_t) or "").strip()

        mid = int(message_id or 0)
        live_msg = None
        if mid <= 0 and getattr(ctx, "reply_to_id", None):
            try:
                cand_msg = await ctx.client.get_messages(ctx.chat_id, ids=int(ctx.reply_to_id))
                if cand_msg is not None and isinstance(getattr(cand_msg, "media", None), MessageMediaPoll):
                    mid = int(getattr(cand_msg, "id", 0) or int(ctx.reply_to_id))
                    live_msg = cand_msg
            except Exception:
                pass
        if mid <= 0:
            try:
                active_p = await _load_chat_polls(limit_p=8) or []
                for pl in active_p:
                    if not pl.get("closed") and int(pl.get("msg_id") or 0) > 0:
                        mid = int(pl["msg_id"])
                        break
            except Exception:
                pass
        if mid <= 0:
            return "Не указан message_id опроса и в чате не найден активный опрос."

        if live_msg is None:
            try:
                live_msg = await ctx.client.get_messages(ctx.chat_id, ids=mid)
            except Exception:
                live_msg = None

        poll_q = ""
        poll_closed = False
        poll_quiz = False
        poll_multi = False
        answers: list[tuple[int, str, bytes]] = []

        if live_msg is not None and isinstance(getattr(live_msg, "media", None), MessageMediaPoll):
            p_obj = live_msg.media.poll
            poll_q = _ans_text(getattr(p_obj, "question", ""))
            poll_closed = bool(getattr(p_obj, "closed", False))
            poll_quiz = bool(getattr(p_obj, "quiz", False))
            poll_multi = bool(getattr(p_obj, "multiple_choice", False))
            for idx_a, ans in enumerate(getattr(p_obj, "answers", None) or []):
                opt_b = getattr(ans, "option", b"")
                if isinstance(opt_b, str):
                    opt_b = opt_b.encode("utf-8")
                answers.append((idx_a, _ans_text(getattr(ans, "text", "")), bytes(opt_b)))
            # Ensure pre-existing poll is seeded in chat_polls before voting/retracting
            if getattr(ctx, "db", None) is not None and hasattr(ctx.db, "upsert_chat_poll"):
                try:
                    from ..context_enrichment import extract_poll_snapshot

                    seed_snap = extract_poll_snapshot(live_msg, int(ctx.chat_id), int(getattr(ctx, "thread_id", 0) or 0))
                    if seed_snap:
                        await ctx.db.upsert_chat_poll(**seed_snap)
                except Exception:
                    pass
        else:
            cached_polls = await _load_chat_polls(limit_p=16) or []
            for pl in cached_polls:
                if int(pl.get("msg_id") or 0) == mid:
                    poll_q = str(pl.get("question") or "")
                    poll_closed = bool(pl.get("closed"))
                    poll_quiz = bool(pl.get("is_quiz"))
                    for idx_a, o in enumerate(pl.get("options") or []):
                        try:
                            ob = _b64.b64decode(o.get("option_b64") or "") if o.get("option_b64") else str(idx_a).encode("ascii")
                        except Exception:
                            ob = str(idx_a).encode("ascii")
                        answers.append((idx_a, str(o.get("text") or ""), ob))
                    break

        if not answers:
            return f"Сообщение #{mid} не является опросом Telegram или его варианты недоступны."
        if poll_closed:
            return f"Опрос #{mid} («{poll_q}») уже закрыт — голосовать нельзя."

        is_retract = (act == "retract") or (
            isinstance(vote_options, list) and len(vote_options) == 0
        ) or (
            isinstance(vote_options, str) and vote_options.strip().lower() in ("", "retract", "none", "cancel", "отменить", "снять")
        )
        if is_retract:
            if poll_quiz:
                return f"В викторине #{mid} («{poll_q}») Telegram не позволяет отменить отданный голос."
            upd_ret = await ctx.sender.run_action_safe(
                ctx.chat_id,
                lambda: ctx.client(SendVoteRequest(peer=ctx.chat_id, msg_id=mid, options=[])),
                remember_own=False,
            )
            await _persist_poll_updates(upd_ret, mid)
            return f"Голос в опросе #{mid} («{poll_q}») отменён (options=[])."

        raw_sels = vote_options if isinstance(vote_options, (list, tuple)) else ([vote_options] if vote_options is not None else [])
        chosen: list[tuple[int, str, bytes]] = []
        seen_idx: set[int] = set()
        for sel in raw_sels:
            if isinstance(sel, bool) or sel is None:
                continue
            matched: Optional[tuple[int, str, bytes]] = None
            if isinstance(sel, int):
                for tup in answers:
                    if tup[0] == sel:
                        matched = tup
                        break
            else:
                s_raw = str(sel).strip()
                s_low = s_raw.lower()
                if s_low:
                    # 1. Exact option text match FIRST (handles numeric answers like "2026" or "2"!)
                    for tup in answers:
                        if tup[1].lower() == s_low:
                            matched = tup
                            break
                    # 2. 0-based integer index fallback if string is pure digits
                    if matched is None and s_raw.isdigit():
                        si = int(s_raw)
                        for tup in answers:
                            if tup[0] == si:
                                matched = tup
                                break
                    # 3. Substring match fallback
                    if matched is None:
                        for tup in answers:
                            if s_low in tup[1].lower():
                                matched = tup
                                break
            if matched is not None and matched[0] not in seen_idx:
                seen_idx.add(matched[0])
                chosen.append(matched)

        if not chosen:
            avail_s = ", ".join(f"[{i}] «{t}»" for i, t, _ in answers)
            return f"Не удалось сопоставить вариант {vote_options!r} с опросом #{mid} («{poll_q}»). Доступны: {avail_s}."

        multi_note = ""
        if not poll_multi and len(chosen) > 1:
            chosen = [chosen[0]]
            multi_note = " (опрос с одним вариантом — выбран первый)"

        opt_bytes_list = [b for _, _, b in chosen]
        upd_res = await ctx.sender.run_action_safe(
            ctx.chat_id,
            lambda: ctx.client(SendVoteRequest(peer=ctx.chat_id, msg_id=mid, options=opt_bytes_list)),
            remember_own=False,
        )
        await _persist_poll_updates(upd_res, mid)

        chosen_lbls = ", ".join(f"[{i}] «{t}»" for i, t, _ in chosen)
        raw_codes = [b.decode("ascii", errors="replace") for b in opt_bytes_list]
        return f"Проголосовал в опросе #{mid} («{poll_q}»): выбрал {chosen_lbls}{multi_note} (options={raw_codes})."

    # Default action == "create"
    q = (question or "").strip()[:255]
    opts = [str(o or "").strip()[:100] for o in (options or ()) if str(o or "").strip()][:10]
    if not q or len(opts) < 2:
        return "Для создания опроса нужны question и минимум 2 варианта в options (или передай action='vote', message_id=..., vote_options=[...] чтобы проголосовать)."
    if ctx.client is None:
        return "Telegram-клиент недоступен."
    from telethon.tl.types import InputMediaPoll, Poll, PollAnswer, TextWithEntities

    def _to_twe(s: str) -> Any:
        try:
            return TextWithEntities(text=s, entities=[])
        except Exception:
            return s

    poll_answers = [PollAnswer(text=_to_twe(o), option=str(i).encode("ascii")) for i, o in enumerate(opts)]
    corr_idx = max(0, min(len(opts) - 1, int(correct_option_id or 0)))
    import inspect as _insp
    _poll_kw: dict[str, Any] = {
        "id": int(time.time() * 1000) & 0x7FFFFFFF,
        "question": _to_twe(q),
        "answers": poll_answers,
        "public_voters": (not bool(is_anonymous)),
        "multiple_choice": (bool(multiple_answers) and not bool(is_quiz)),
        "quiz": bool(is_quiz),
    }
    if "hash" in _insp.signature(Poll.__init__).parameters:
        _poll_kw["hash"] = 0
    poll = Poll(**_poll_kw)
    media_kw: dict[str, Any] = {"poll": poll}
    if is_quiz:
        # Telethon >=1.42 expects List[int] option indices; older Telethon expects List[bytes]
        _imp_ann = str(_insp.signature(InputMediaPoll.__init__).parameters.get("correct_answers", ""))
        media_kw["correct_answers"] = [corr_idx] if "int" in _imp_ann else [str(corr_idx).encode("ascii")]
        if explanation and explanation.strip():
            media_kw["solution"] = explanation.strip()[:200]
            media_kw["solution_entities"] = []
    media_poll = InputMediaPoll(**media_kw)
    reply_target = getattr(ctx, "delivery_reply", ctx.msg_id) or getattr(ctx, "delivery_topic", ctx.thread_id) or None
    sent = await ctx.sender.run_action_safe(
        ctx.chat_id,
        lambda: send_in_topic(ctx.client.send_file, ctx.chat_id, media_poll,
                              thread_id=getattr(ctx, "delivery_topic", ctx.thread_id), reply_to=reply_target),
    )
    mid = int(getattr(sent, "id", 0) or 0)
    if mid:
        ctx.sent_msg_ids_in_turn.append(mid)
    psnap = None
    if getattr(ctx, "db", None) is not None and hasattr(ctx.db, "upsert_chat_poll"):
        try:
            from ..context_enrichment import extract_poll_snapshot
            psnap = extract_poll_snapshot(sent, int(ctx.chat_id), int(getattr(ctx, "delivery_topic", ctx.thread_id) or 0))
            if psnap:
                await ctx.db.upsert_chat_poll(**psnap)
        except Exception:
            pass
    from ..context_enrichment import format_poll_media_desc
    poll_desc = format_poll_media_desc(psnap) if psnap else f"{'Викторина' if is_quiz else 'Опрос'}: «{q}» [{' / '.join(opts[:6])}]"
    if callable(record_fn):
        try:
            await record_fn(mid or None, "опрос", poll_desc, caption=q)
        except Exception:
            pass
    elif mid and getattr(ctx, "db", None) is not None and hasattr(ctx.db, "save_message"):
        try:
            b_name = str(getattr(getattr(ctx, "settings", None), "bot_name", "") or "Славик")
            await ctx.db.save_message(
                chat_id=int(ctx.chat_id),
                msg_id=mid,
                sender_id=0,
                sender_name=b_name,
                sender_username="",
                reply_to_msg_id=(int(reply_target) if reply_target else None),
                text=q,
                media_type="опрос",
                media_desc=poll_desc,
                is_bot=True,
                thread_id=int(getattr(ctx, "delivery_topic", ctx.thread_id) or 0),
            )
        except Exception:
            pass
    ctx.sent_media_in_turn = True
    kind_lbl = "викторина" if is_quiz else "опрос"
    return f"Нативный {kind_lbl} отправлен в чат (#{mid}): «{q}» ({len(opts)} вариантов)."


async def exec_send_dice(ctx: Any, *, emoji: str = "🎲", record_fn: Any = None) -> str:
    """Host-side zero-Docker Telegram interactive dice sender (🎲🎯🏀⚽🎳🎰)."""
    if ctx.client is None:
        return "Telegram-клиент недоступен."
    from telethon.tl.types import InputMediaDice
    from ..context_enrichment import format_dice_desc, resolve_dice_emoji

    em = resolve_dice_emoji(emoji)
    reply_target = getattr(ctx, "delivery_reply", ctx.msg_id) or getattr(ctx, "delivery_topic", ctx.thread_id) or None
    sent = await ctx.sender.run_action_safe(
        ctx.chat_id,
        lambda: send_in_topic(ctx.client.send_file, ctx.chat_id, InputMediaDice(emoticon=em),
                              thread_id=getattr(ctx, "delivery_topic", ctx.thread_id), reply_to=reply_target),
    )
    mid = int(getattr(sent, "id", 0) or 0)
    val = getattr(getattr(sent, "media", None), "value", None)
    desc = format_dice_desc(em, val)
    if mid:
        ctx.sent_msg_ids_in_turn.append(mid)
    if callable(record_fn):
        await record_fn(mid or None, "кубик", desc, caption="")
    ctx.sent_media_in_turn = True
    ctx.media_sends_in_turn = int(getattr(ctx, "media_sends_in_turn", 0) or 0) + 1
    return f"Интерактивный эмодзи отправлен в чат (#{mid}): {desc} (value={val})."
