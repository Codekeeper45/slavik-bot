"""Stream / long-video moment finder ("нарезатор моментов").

Pipeline (idea from Orbitum's setup in Тостер 05.12.2026): ffmpeg pulls the audio, a light speech model turns
it into text in 600-second slices, a fast LLM reads the slices to find the moment, then the moment is refined
minute by minute and cut into a short clip.

Host needs ffmpeg plus `yt-dlp[default]` and `deno` in the bot venv (installed on Kubik 05.12.2026 with
`uv pip install --python .venv/bin/python "yt-dlp[default]" deno`).

Everything heavy runs on the host as a background job; the sandbox only calls small RPCs
(media_index / media_status / media_find / media_clip), so tool schemas do not grow.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import shutil
import time
from pathlib import Path
from typing import Any, Optional

from .telemetry import emit_event

log = logging.getLogger("slavik.stream_moments")

CHUNK_SEC = 600
REFINE_SEC = 60
MAX_DURATION_SEC = 8 * 3600
MAX_AUDIO_BYTES = 600 * 1024 * 1024
MAX_CLIP_SEC = 90
CACHE_TTL_SEC = 3 * 86400

SCHEMA = """
CREATE TABLE IF NOT EXISTS media_sources (
    source_key TEXT PRIMARY KEY,
    url TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    duration REAL NOT NULL DEFAULT 0,
    chat_id INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'queued',
    chunks_total INTEGER NOT NULL DEFAULT 0,
    chunks_done INTEGER NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS media_transcripts (
    source_key TEXT NOT NULL,
    seg_idx INTEGER NOT NULL,
    seg_start REAL NOT NULL,
    seg_end REAL NOT NULL,
    text TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (source_key, seg_idx)
);
"""


def source_key_for(src: str) -> str:
    return hashlib.sha1(str(src).strip().encode("utf-8")).hexdigest()[:12]


def fmt_ts(sec: float) -> str:
    s = int(max(0, sec))
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}"


def _ytdlp_base_opts() -> dict[str, Any]:
    """Common yt-dlp options; points it at the deno shipped in the venv (YouTube needs a JS runtime)."""
    import sys

    opts: dict[str, Any] = {"quiet": True, "no_warnings": True, "noplaylist": True, "noprogress": True}
    deno = Path(sys.executable).parent / "deno"
    if deno.is_file():
        opts["js_runtimes"] = {"deno": {"path": str(deno)}}
    return opts


def _with_timecode(url: str, sec: float) -> str:
    if not url.startswith("http"):
        return ""
    if "youtu" in url:
        sep = "&" if "?" in url else "?"
        return f"{url}{sep}t={int(sec)}"
    if "twitch.tv" in url:
        s = int(sec)
        sep = "&" if "?" in url else "?"
        return f"{url}{sep}t={s // 3600}h{s % 3600 // 60}m{s % 60}s"
    return url


async def _run(cmd: list[str], timeout: float) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        raise
    return int(proc.returncode or 0), (out or b"").decode("utf-8", "ignore")[-1500:]


class StreamMoments:
    def __init__(self, settings: Any, db: Any, llm: Any, cache_dir: Optional[Path] = None):
        self.settings = settings
        self.db = db
        self.llm = llm
        self.cache_dir = cache_dir or (Path(settings.db_path).resolve().parent / "media_cache")
        self._tasks: dict[str, asyncio.Task] = {}
        self._schema_ok = False

    async def _ensure_schema(self) -> None:
        if self._schema_ok or self.db is None or self.db.conn is None:
            return
        await self.db.conn.executescript(SCHEMA)
        await self.db.conn.commit()
        self._schema_ok = True

    async def _set(self, key: str, **fields: Any) -> None:
        fields["updated_at"] = time.time()
        cols = ", ".join(f"{k} = ?" for k in fields)
        await self.db.conn.execute(f"UPDATE media_sources SET {cols} WHERE source_key = ?", (*fields.values(), key))
        await self.db.conn.commit()

    async def status(self, key: str) -> dict[str, Any]:
        await self._ensure_schema()
        cur = await self.db.conn.execute("SELECT * FROM media_sources WHERE source_key = ?", (key,))
        row = await cur.fetchone()
        if not row:
            return {"ok": False, "error": f"источник {key} не найден — сначала media_index(url)"}
        d = dict(row)
        d["ok"] = True
        d["running"] = key in self._tasks and not self._tasks[key].done()
        return d

    # ---------------------------------------------------------------- indexing
    async def start_index(self, source: str, *, chat_id: int, client: Any = None) -> dict[str, Any]:
        """Queue background indexing of a URL (YouTube/Twitch/VK/direct file) or a chat video `#msg_id`."""
        await self._ensure_schema()
        src = str(source or "").strip()
        if not src:
            return {"ok": False, "error": "нужен url или #msg_id"}
        is_msg = src.lstrip("#").isdigit()
        key = source_key_for(f"{chat_id}:{src}" if is_msg else src)
        st = await self.status(key)
        if st.get("ok") and (st["status"] == "done" or st.get("running")):
            return {"ok": True, "source_key": key, "status": st["status"], "title": st.get("title", ""), "already": True}
        now = time.time()
        await self.db.conn.execute(
            """INSERT INTO media_sources(source_key, url, chat_id, status, created_at, updated_at)
               VALUES (?, ?, ?, 'queued', ?, ?)
               ON CONFLICT(source_key) DO UPDATE SET status='queued', error='', updated_at=excluded.updated_at""",
            (key, src, int(chat_id), now, now),
        )
        await self.db.conn.commit()
        task = asyncio.create_task(self._index_job(key, src, int(chat_id), client))
        self._tasks[key] = task
        return {"ok": True, "source_key": key, "status": "queued"}

    async def _fetch_audio(self, key: str, src: str, chat_id: int, client: Any, work: Path) -> tuple[Path, str, float]:
        if src.lstrip("#").isdigit():
            if client is None:
                raise RuntimeError("нет клиента Telegram для скачивания видео из чата")
            m = await client.get_messages(chat_id, ids=int(src.lstrip("#")))
            if not m or not m.media:
                raise RuntimeError(f"в сообщении {src} нет видео/аудио")
            size = int(getattr(getattr(m, "file", None), "size", 0) or 0)
            if size > 2 * 1024 * 1024 * 1024:
                raise RuntimeError("файл больше 2 ГБ")
            raw_path = Path(await client.download_media(m, file=str(work / "source")))
            title = (m.raw_text or "").strip()[:120] or f"видео #{src.lstrip('#')}"
            return raw_path, title, 0.0
        try:
            import yt_dlp  # type: ignore
        except ImportError as e:
            raise RuntimeError("на сервере не установлен yt-dlp") from e

        def _dl() -> tuple[Path, str, float]:
            opts = {
                **_ytdlp_base_opts(),
                "format": "bestaudio[filesize<600M]/bestaudio/best[height<=360]",
                "outtmpl": str(work / "source.%(ext)s"),
                "max_filesize": MAX_AUDIO_BYTES,
            }
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(src, download=False)
                if info.get("is_live"):
                    raise RuntimeError("стрим ещё идёт — дождись записи (VOD)")
                dur = float(info.get("duration") or 0)
                if dur > MAX_DURATION_SEC:
                    raise RuntimeError(f"слишком длинно ({fmt_ts(dur)}), максимум {fmt_ts(MAX_DURATION_SEC)}")
                ydl.download([src])
            files = sorted(work.glob("source.*"))
            if not files:
                raise RuntimeError("yt-dlp ничего не скачал")
            return files[0], str(info.get("title") or "")[:200], dur

        return await asyncio.to_thread(_dl)

    async def _index_job(self, key: str, src: str, chat_id: int, client: Any) -> None:
        t0 = time.monotonic()
        work = self.cache_dir / key
        try:
            self._cleanup_old()
            work.mkdir(parents=True, exist_ok=True)
            await self._set(key, status="downloading")
            raw, title, dur = await self._fetch_audio(key, src, chat_id, client, work)
            await self._set(key, title=title, duration=dur, status="slicing")
            seg_dir = work / "seg"
            seg_dir.mkdir(exist_ok=True)
            code, out = await _run(
                ["ffmpeg", "-nostdin", "-y", "-i", str(raw), "-vn", "-ac", "1", "-ar", "16000", "-c:a", "libopus",
                 "-b:a", "24k", "-f", "segment", "-segment_time", str(CHUNK_SEC), str(seg_dir / "s%04d.ogg")],
                timeout=1800,
            )
            if code != 0:
                raise RuntimeError(f"ffmpeg: {out[-300:]}")
            if raw.exists() and raw.suffix not in (".mp4", ".mkv", ".webm"):
                raw.unlink(missing_ok=True)
            segs = sorted(seg_dir.glob("s*.ogg"))
            if not segs:
                raise RuntimeError("после нарезки нет аудио")
            if not dur:
                dur = float(len(segs) * CHUNK_SEC)
            await self._set(key, status="transcribing", chunks_total=len(segs), chunks_done=0, duration=dur)
            sem = asyncio.Semaphore(4)
            done = 0

            async def _one(i: int, p: Path) -> None:
                nonlocal done
                async with sem:
                    txt = ""
                    for attempt in range(2):
                        try:
                            txt = (await self.llm.transcribe_audio(p.read_bytes(), mime_type="audio/ogg") or "").strip()
                            break
                        except Exception as e:
                            log.debug("stt seg %s/%s failed (%s): %s", key, i, attempt, e)
                            await asyncio.sleep(2.0)
                    await self.db.conn.execute(
                        "INSERT OR REPLACE INTO media_transcripts(source_key, seg_idx, seg_start, seg_end, text) VALUES (?,?,?,?,?)",
                        (key, i, i * CHUNK_SEC, min(dur, (i + 1) * CHUNK_SEC), txt),
                    )
                    done += 1
                    await self._set(key, chunks_done=done)

            await asyncio.gather(*(_one(i, p) for i, p in enumerate(segs)))
            await self._set(key, status="done")
            emit_event("media_index", chat_id=chat_id, ok=True, ms=int((time.monotonic() - t0) * 1000),
                       data={"source_key": key, "chunks": len(segs), "duration": dur, "title": title[:80]})
        except Exception as e:
            log.warning("media index %s failed: %s", key, e)
            await self._set(key, status="error", error=str(e)[:300])
            emit_event("media_index", chat_id=chat_id, ok=False, error=str(e)[:200], data={"source_key": key})

    def _cleanup_old(self) -> None:
        if not self.cache_dir.is_dir():
            return
        now = time.time()
        for d in self.cache_dir.iterdir():
            try:
                if d.is_dir() and now - d.stat().st_mtime > CACHE_TTL_SEC:
                    shutil.rmtree(d, ignore_errors=True)
            except Exception:
                pass

    # ---------------------------------------------------------------- search
    async def find(self, key: str, query: str, *, top: int = 3, refine: bool = True) -> dict[str, Any]:
        st = await self.status(key)
        if not st.get("ok"):
            return st
        if st["status"] != "done":
            return {"ok": False, "error": f"индексация ещё идёт: {st['status']} {st['chunks_done']}/{st['chunks_total']}"}
        cur = await self.db.conn.execute(
            "SELECT seg_idx, seg_start, seg_end, text FROM media_transcripts WHERE source_key = ? ORDER BY seg_idx", (key,)
        )
        segs = [dict(r) for r in await cur.fetchall()]
        body = "\n\n".join(f"[кусок {s['seg_idx']} | {fmt_ts(s['seg_start'])}–{fmt_ts(s['seg_end'])}]\n{s['text'][:6000]}" for s in segs)
        prompt = (
            f"Расшифровка записи «{st.get('title') or ''}» кусками по {CHUNK_SEC // 60} минут.\n"
            f"Найди момент(ы), которые лучше всего подходят под запрос: «{query}».\n"
            f"Верни строго JSON-массив до {int(top)} объектов: "
            '[{"seg_idx": N, "quote": "дословная фраза из расшифровки", "why": "коротко"}] — самые подходящие первыми. '
            "Если ничего не подходит, верни []. Ничего не выдумывай.\n\n" + body
        )
        res = await self.llm.chat_complete(
            [{"role": "user", "content": prompt}],
            model=getattr(self.settings, "default_aux_model", None),
            temperature=0.1, reasoning_effort="none", max_tokens=900, session_key=f"media_find_{key}",
        )
        cands = _parse_json_list(res.get("content") or "")
        by_idx = {int(s["seg_idx"]): s for s in segs}
        out: list[dict[str, Any]] = []
        for c in cands[: max(1, int(top))]:
            try:
                si = int(c.get("seg_idx"))
            except (TypeError, ValueError):
                continue
            seg = by_idx.get(si)
            if not seg:
                continue
            item = {
                "seg_idx": si,
                "start": float(seg["seg_start"]),
                "end": float(seg["seg_end"]),
                "quote": str(c.get("quote") or "")[:300],
                "why": str(c.get("why") or "")[:200],
                "precision": "кусок 10 мин",
            }
            out.append(item)
        if refine and out:
            try:
                await self._refine(key, out[0], query)
            except Exception as e:
                log.debug("refine failed %s: %s", key, e)
        for it in out:
            it["start_ts"] = fmt_ts(it["start"])
            it["end_ts"] = fmt_ts(it["end"])
            it["link"] = _with_timecode(str(st.get("url") or ""), it["start"])
        return {"ok": True, "source_key": key, "title": st.get("title", ""), "moments": out}

    async def _refine(self, key: str, item: dict[str, Any], query: str) -> None:
        """Narrow a 10-minute hit to ~1 minute: re-transcribe that slice minute by minute and ask again."""
        seg_file = self.cache_dir / key / "seg" / f"s{int(item['seg_idx']):04d}.ogg"
        if not seg_file.is_file():
            return
        sub_dir = self.cache_dir / key / f"sub{int(item['seg_idx'])}"
        sub_dir.mkdir(exist_ok=True)
        code, _ = await _run(
            ["ffmpeg", "-nostdin", "-y", "-i", str(seg_file), "-c", "copy", "-f", "segment",
             "-segment_time", str(REFINE_SEC), str(sub_dir / "m%03d.ogg")],
            timeout=300,
        )
        subs = sorted(sub_dir.glob("m*.ogg"))
        if code != 0 or not subs:
            return
        sem = asyncio.Semaphore(5)

        async def _tr(p: Path) -> str:
            async with sem:
                try:
                    return (await self.llm.transcribe_audio(p.read_bytes(), mime_type="audio/ogg") or "").strip()
                except Exception:
                    return ""

        texts = await asyncio.gather(*(_tr(p) for p in subs))
        base = float(item["start"])
        body = "\n".join(f"[минута {i} | {fmt_ts(base + i * REFINE_SEC)}] {t[:1500]}" for i, t in enumerate(texts))
        res = await self.llm.chat_complete(
            [{"role": "user", "content": (
                f"Запрос: «{query}». Найденная цитата: «{item.get('quote', '')}».\n"
                "Ниже та же запись по минутам. Верни строго JSON-объект "
                '{"minute": N, "minutes_long": 1-3, "quote": "дословно"} — где момент начинается. Ничего не выдумывай.\n\n' + body
            )}],
            model=getattr(self.settings, "default_aux_model", None),
            temperature=0.0, reasoning_effort="none", max_tokens=300, session_key=f"media_refine_{key}",
        )
        m = re.search(r"\{.*\}", res.get("content") or "", re.S)
        if not m:
            return
        try:
            obj = json.loads(m.group(0))
            minute = max(0, min(len(subs) - 1, int(obj.get("minute"))))
            span = max(1, min(3, int(obj.get("minutes_long") or 1)))
        except (TypeError, ValueError, json.JSONDecodeError):
            return
        item["start"] = base + minute * REFINE_SEC
        item["end"] = min(float(item["end"]), item["start"] + span * REFINE_SEC)
        if obj.get("quote"):
            item["quote"] = str(obj["quote"])[:300]
        item["precision"] = "±1 мин"

    # ---------------------------------------------------------------- clip
    async def clip(self, key: str, start: float, end: float, dest: Path, *, chat_id: int = 0, client: Any = None) -> dict[str, Any]:
        """Cut [start, end] (≤90s) as an MP4 ≤720p into `dest` (a sandbox workspace path)."""
        st = await self.status(key)
        if not st.get("ok"):
            return st
        start = max(0.0, float(start))
        end = float(end)
        if end <= start:
            return {"ok": False, "error": "end должен быть больше start"}
        if end - start > MAX_CLIP_SEC:
            end = start + MAX_CLIP_SEC
        src = str(st.get("url") or "")
        work = self.cache_dir / key
        work.mkdir(parents=True, exist_ok=True)
        part = work / f"clip_{int(start)}_{int(end)}"
        if src.lstrip("#").isdigit():
            local = next(iter(sorted(work.glob("source*"))), None)
            if local is None:
                if client is None:
                    return {"ok": False, "error": "исходник удалён из кэша и нет клиента"}
                m = await client.get_messages(int(st.get("chat_id") or chat_id), ids=int(src.lstrip("#")))
                local = Path(await client.download_media(m, file=str(work / "source")))
            in_args = ["-ss", f"{start:.2f}", "-to", f"{end:.2f}", "-i", str(local)]
        else:
            try:
                import yt_dlp  # type: ignore
                from yt_dlp.utils import download_range_func  # type: ignore
            except ImportError:
                return {"ok": False, "error": "на сервере не установлен yt-dlp"}

            def _dl_section() -> Path:
                opts = {
                    **_ytdlp_base_opts(),
                    "format": "bv*[height<=720]+ba/b[height<=720]/b",
                    "outtmpl": str(part) + ".%(ext)s",
                    "download_ranges": download_range_func(None, [(start, end)]),
                    "force_keyframes_at_cuts": True,
                    "merge_output_format": "mp4",
                }
                with yt_dlp.YoutubeDL(opts) as ydl:
                    ydl.download([src])
                got = sorted(work.glob(part.name + ".*"))
                if not got:
                    raise RuntimeError("yt-dlp не скачал фрагмент")
                return got[0]

            try:
                local = await asyncio.to_thread(_dl_section)
            except Exception as e:
                return {"ok": False, "error": f"скачивание фрагмента: {str(e)[:200]}"}
            in_args = ["-i", str(local)]
        dest.parent.mkdir(parents=True, exist_ok=True)
        code, out = await _run(
            ["ffmpeg", "-nostdin", "-y", *in_args, "-vf", "scale='min(1280,iw)':-2", "-c:v", "libx264", "-preset", "veryfast",
             "-crf", "28", "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart", "-fs", str(45 * 1024 * 1024), str(dest)],
            timeout=600,
        )
        if code != 0 or not dest.is_file():
            return {"ok": False, "error": f"ffmpeg: {out[-300:]}"}
        return {"ok": True, "path": dest, "start_ts": fmt_ts(start), "end_ts": fmt_ts(end), "bytes": dest.stat().st_size}


def _parse_json_list(txt: str) -> list[dict[str, Any]]:
    m = re.search(r"\[.*\]", txt or "", re.S)
    if not m:
        return []
    try:
        v = json.loads(m.group(0))
    except json.JSONDecodeError:
        return []
    return [x for x in v if isinstance(x, dict)] if isinstance(v, list) else []
