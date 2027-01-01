"""Stream / long-video moment finder ("нарезатор моментов").

Pipeline (idea from Psikom's setup in Тостер 05.12.2026): ffmpeg pulls the audio, a light speech model turns
it into text in 600-second slices, a fast LLM reads the slices to find the moment, then the moment is refined
minute by minute and cut into a short clip.

Host needs ffmpeg plus `yt-dlp[default]` and `deno` in the bot venv (installed on Kubik 05.12.2026 with
`uv pip install --python .venv/bin/python "yt-dlp[default]" deno`).

Everything heavy runs on the host as a background job; the sandbox only calls small RPCs
(media_index / media_status / media_find / media_clip), so tool schemas do not grow.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import re
import shutil
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .netguard import SSRFError, assert_public_url, check_url_static
from .telemetry import emit_event

log = logging.getLogger("slavik.stream_moments")

CHUNK_SEC = 600
REFINE_SEC = 60
MAX_DURATION_SEC = 8 * 3600
NON_OWNER_MAX_DURATION_SEC = 30 * 60
MAX_AUDIO_BYTES = 600 * 1024 * 1024
MAX_CLIP_DOWNLOAD_BYTES = 350 * 1024 * 1024
MAX_CLIP_BYTES = 48 * 1024 * 1024
MAX_CLIP_SEC = 90
CACHE_TTL_SEC = 24 * 3600
MAX_CACHE_BYTES = 800 * 1024 * 1024
MAX_FIND_PROMPT_CHARS = 120_000
YTDLP_INDEX_TIMEOUT_SEC = 300.0
YTDLP_CLIP_TIMEOUT_SEC = 150.0
FFMPEG_CLIP_TIMEOUT_SEC = 240.0

# Explicit allowlist of public video/stream extractors (disables yt-dlp's `generic` / `file:` / playlist extractors).
ALLOWED_YTDLP_EXTRACTORS = [
    r"(?i)^(youtube|twitch:(vod|clips)|vk|vkvideo|rutube|kick:(vod|clips)|vimeo|dailymotion|trovo:vod|bilibili|twitter|tiktok|instagram|reddit|soundcloud|coub|ok|dzen|rumble|odysee)$",
]

SCHEMA_STMTS = (
    """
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
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS media_transcripts (
        source_key TEXT NOT NULL,
        seg_idx INTEGER NOT NULL,
        seg_start REAL NOT NULL,
        seg_end REAL NOT NULL,
        text TEXT NOT NULL DEFAULT '',
        PRIMARY KEY (source_key, seg_idx)
    )
    """,
)


def source_key_for(src: str) -> str:
    return hashlib.sha1(str(src).strip().encode("utf-8")).hexdigest()[:12]


def fmt_ts(sec: float) -> str:
    s = int(max(0, sec))
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}"


def _ytdlp_base_opts() -> dict[str, Any]:
    """Common yt-dlp options; points it at the deno shipped in the venv (YouTube needs a JS runtime)."""
    import sys

    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "noprogress": True,
        "socket_timeout": 20,
        "max_downloads": 1,
        "playlist_items": "1",
        "allowed_extractors": list(ALLOWED_YTDLP_EXTRACTORS),
    }
    deno = Path(sys.executable).parent / "deno"
    if deno.is_file():
        opts["js_runtimes"] = {"deno": {"path": str(deno)}}
    return opts


def _with_timecode(url: str, sec: float) -> str:
    if not url.startswith(("http://", "https://")):
        return ""
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    host = (parts.hostname or "").lower()
    s = int(max(0, sec))
    if "youtu" in host:
        t_val = str(s)
    elif "twitch.tv" in host:
        t_val = f"{s // 3600}h{s % 3600 // 60}m{s % 60}s"
    else:
        return url
    q = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != "t"]
    q.append(("t", t_val))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(q), parts.fragment))


async def _run(cmd: list[str], timeout: float) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            try:
                await proc.wait()
            except Exception:
                pass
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

    def _write_lock(self):
        lk = getattr(self.db, "_write_lock", None)
        return lk if lk is not None else contextlib.nullcontext()

    def _prune_done_tasks(self) -> None:
        for k in [k for k, t in self._tasks.items() if t.done()]:
            self._tasks.pop(k, None)

    async def stop(self) -> None:
        tasks = [t for t in self._tasks.values() if not t.done()]
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()

    async def _ensure_schema(self) -> None:
        if self._schema_ok or self.db is None or self.db.conn is None:
            return
        async with self._write_lock():
            if self._schema_ok:
                return
            for stmt in SCHEMA_STMTS:
                await self.db.conn.execute(stmt)
            await self.db.conn.commit()
            self._schema_ok = True

    async def _set(self, key: str, **fields: Any) -> None:
        fields["updated_at"] = time.time()
        cols = ", ".join(f"{k} = ?" for k in fields)
        async with self._write_lock():
            await self.db.conn.execute(f"UPDATE media_sources SET {cols} WHERE source_key = ?", (*fields.values(), key))
            await self.db.conn.commit()

    async def status(self, key: str, *, chat_id: Optional[int] = None) -> dict[str, Any]:
        await self._ensure_schema()
        cur = await self.db.ro_conn.execute("SELECT * FROM media_sources WHERE source_key = ?", (key,))
        row = await cur.fetchone()
        if not row:
            return {"ok": False, "error": f"источник {key} не найден — сначала media_index(url)"}
        d = dict(row)
        if chat_id is not None and int(chat_id) != 0 and int(d.get("chat_id") or 0) != int(chat_id):
            return {"ok": False, "error": f"источник {key} не найден в этом чате"}
        d["ok"] = True
        d["running"] = key in self._tasks and not self._tasks[key].done()
        return d

    # ---------------------------------------------------------------- indexing
    async def start_index(
        self,
        source: str,
        *,
        chat_id: int,
        client: Any = None,
        max_duration_sec: int = MAX_DURATION_SEC,
        audio_model: Optional[str] = None,
    ) -> dict[str, Any]:
        """Queue background indexing of a public video URL (YouTube/Twitch/VK/etc.) or a chat video `#msg_id`."""
        await self._ensure_schema()
        self._prune_done_tasks()
        src = str(source or "").strip()
        if not src:
            return {"ok": False, "error": "нужен url или #msg_id"}
        is_msg = src.lstrip("#").isdigit()
        if not is_msg:
            try:
                await assert_public_url(src)
            except SSRFError as e:
                return {"ok": False, "error": f"URL заблокирован защитой от SSRF: {e}"}
        # Scope EVERY source_key strictly to chat_id so transcripts/files never leak across chats.
        key = source_key_for(f"{int(chat_id)}:{src}")
        st = await self.status(key, chat_id=int(chat_id))
        if st.get("ok") and (st["status"] == "done" or st.get("running")):
            return {"ok": True, "source_key": key, "status": st["status"], "title": st.get("title", ""), "already": True}
        now = time.time()
        async with self._write_lock():
            await self.db.conn.execute(
                """INSERT INTO media_sources(source_key, url, chat_id, status, created_at, updated_at)
                   VALUES (?, ?, ?, 'queued', ?, ?)
                   ON CONFLICT(source_key) DO UPDATE SET status='queued', error='', updated_at=excluded.updated_at""",
                (key, src, int(chat_id), now, now),
            )
            await self.db.conn.commit()
        eff_max_dur = max(60, min(MAX_DURATION_SEC, int(max_duration_sec or MAX_DURATION_SEC)))
        task = asyncio.create_task(
            self._index_job(key, src, int(chat_id), client, max_duration_sec=eff_max_dur, audio_model=audio_model)
        )
        self._tasks[key] = task
        task.add_done_callback(lambda _t, _k=key: self._tasks.pop(_k, None) if self._tasks.get(_k) is _t else None)
        return {"ok": True, "source_key": key, "status": "queued"}

    async def _fetch_audio(
        self,
        key: str,
        src: str,
        chat_id: int,
        client: Any,
        work: Path,
        *,
        max_duration_sec: int = MAX_DURATION_SEC,
    ) -> tuple[Path, str, float]:
        if src.lstrip("#").isdigit():
            if client is None:
                raise RuntimeError("нет клиента Telegram для скачивания видео из чата")
            m = await client.get_messages(chat_id, ids=int(src.lstrip("#")))
            if not m or not m.media:
                raise RuntimeError(f"в сообщении {src} нет видео/аудио")
            size = int(getattr(getattr(m, "file", None), "size", 0) or 0)
            if size > MAX_AUDIO_BYTES:
                raise RuntimeError(f"файл слишком большой ({size // (1024 * 1024)} МБ, лимит {MAX_AUDIO_BYTES // (1024 * 1024)} МБ)")
            dl_p = await client.download_media(m, file=str(work / "source"))
            if not dl_p:
                raise RuntimeError("не удалось скачать медиа из сообщения")
            raw_path = Path(dl_p)
            title = (m.raw_text or "").strip()[:120] or f"видео #{src.lstrip('#')}"
            return raw_path, title, 0.0
        await assert_public_url(src)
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
                if not isinstance(info, dict):
                    raise RuntimeError("yt-dlp не вернул метаданные")
                if info.get("_type") in ("playlist", "multi_video") or "entries" in info:
                    raise RuntimeError("плейлисты и каналы не поддерживаются — передай ссылку на конкретное видео")
                if info.get("is_live") or info.get("live_status") in ("is_live", "is_upcoming"):
                    raise RuntimeError("стрим ещё идёт — дождись записи (VOD)")
                dur = float(info.get("duration") or 0)
                if dur <= 0:
                    raise RuntimeError("не удалось определить длительность видео")
                if dur > max_duration_sec:
                    raise RuntimeError(f"слишком длинно ({fmt_ts(dur)}), максимум {fmt_ts(max_duration_sec)}")
                media_url = str(info.get("url") or "")
                if media_url:
                    ok_u, why_u = check_url_static(media_url)
                    if not ok_u:
                        raise RuntimeError(f"внутренний адрес медиа заблокирован: {why_u}")
                ydl.download([src])
            files = sorted(work.glob("source.*"))
            if not files:
                raise RuntimeError("yt-dlp ничего не скачал")
            return files[0], str(info.get("title") or "")[:200], dur

        return await asyncio.wait_for(asyncio.to_thread(_dl), timeout=YTDLP_INDEX_TIMEOUT_SEC)

    async def _index_job(
        self,
        key: str,
        src: str,
        chat_id: int,
        client: Any,
        *,
        max_duration_sec: int = MAX_DURATION_SEC,
        audio_model: Optional[str] = None,
    ) -> None:
        t0 = time.monotonic()
        work = self.cache_dir / key
        try:
            self._cleanup_old()
            work.mkdir(parents=True, exist_ok=True)
            await self._set(key, status="downloading")
            raw, title, dur = await self._fetch_audio(key, src, chat_id, client, work, max_duration_sec=max_duration_sec)
            await self._set(key, title=title, duration=dur, status="slicing")
            seg_dir = work / "seg"
            seg_dir.mkdir(exist_ok=True)
            code, out = await _run(
                ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-nostats", "-y", "-i", str(raw),
                 "-vn", "-ac", "1", "-ar", "16000", "-c:a", "libopus", "-b:a", "24k",
                 "-f", "segment", "-segment_time", str(CHUNK_SEC), str(seg_dir / "s%04d.ogg")],
                timeout=1200,
            )
            if code != 0:
                raise RuntimeError(f"ffmpeg: {out[-300:]}")
            if raw.exists() and raw.suffix.lower() not in (".mp4", ".mkv", ".webm"):
                raw.unlink(missing_ok=True)
            segs = sorted(seg_dir.glob("s*.ogg"))
            if not segs:
                raise RuntimeError("после нарезки нет аудио")
            if not dur:
                dur = float(len(segs) * CHUNK_SEC)
            if dur > max_duration_sec + CHUNK_SEC:
                raise RuntimeError(f"слишком длинно ({fmt_ts(dur)}), максимум {fmt_ts(max_duration_sec)}")
            await self._set(key, status="transcribing", chunks_total=len(segs), chunks_done=0, duration=dur)
            sem = asyncio.Semaphore(4)
            done = 0
            non_empty = 0

            async def _one(i: int, p: Path) -> None:
                nonlocal done, non_empty
                async with sem:
                    txt = ""
                    raw_ogg = await asyncio.to_thread(p.read_bytes)
                    for attempt in range(2):
                        try:
                            kw = {"mime_type": "audio/ogg"}
                            if audio_model:
                                kw["model"] = audio_model
                            txt = (await self.llm.transcribe_audio(raw_ogg, **kw) or "").strip()
                            if txt:
                                break
                            if attempt == 0:
                                await asyncio.sleep(2.0)
                        except Exception as e:
                            log.debug("stt seg %s/%s failed (%s): %s", key, i, attempt, e)
                            if attempt == 0:
                                await asyncio.sleep(2.0)
                    if txt:
                        non_empty += 1
                    async with self._write_lock():
                        await self.db.conn.execute(
                            "INSERT OR REPLACE INTO media_transcripts(source_key, seg_idx, seg_start, seg_end, text) VALUES (?,?,?,?,?)",
                            (key, i, i * CHUNK_SEC, min(dur, (i + 1) * CHUNK_SEC), txt),
                        )
                        done += 1
                        await self.db.conn.execute(
                            "UPDATE media_sources SET chunks_done = ?, updated_at = ? WHERE source_key = ?",
                            (done, time.time(), key),
                        )
                        await self.db.conn.commit()

            await asyncio.gather(*(_one(i, p) for i, p in enumerate(segs)))
            if segs and non_empty == 0:
                raise RuntimeError("распознавание речи вернуло пустой результат для всех фрагментов")
            await self._set(key, status="done")
            self._cleanup_old()
            emit_event("media_index", chat_id=chat_id, ok=True, ms=int((time.monotonic() - t0) * 1000),
                       data={"source_key": key, "chunks": len(segs), "duration": dur, "title": title[:80]})
        except asyncio.CancelledError:
            shutil.rmtree(work, ignore_errors=True)
            raise
        except Exception as e:
            log.warning("media index %s failed: %s", key, e)
            shutil.rmtree(work, ignore_errors=True)
            try:
                await self._set(key, status="error", error=str(e)[:300])
            except Exception:
                pass
            emit_event("media_index", chat_id=chat_id, ok=False, error=str(e)[:200], data={"source_key": key})

    def _cleanup_old(self) -> None:
        if not self.cache_dir.is_dir():
            return
        now = time.time()
        active_keys = {k for k, t in self._tasks.items() if not t.done()}
        entries: list[tuple[float, int, Path]] = []
        total_bytes = 0
        for d in self.cache_dir.iterdir():
            try:
                if not d.is_dir() or d.name in active_keys:
                    continue
                mtime = d.stat().st_mtime
                if now - mtime > CACHE_TTL_SEC:
                    shutil.rmtree(d, ignore_errors=True)
                    continue
                sz = sum(f.stat().st_size for f in d.rglob("*") if f.is_file())
                total_bytes += sz
                entries.append((mtime, sz, d))
            except Exception:
                pass
        if total_bytes > MAX_CACHE_BYTES:
            entries.sort(key=lambda x: x[0])
            for _, sz, d in entries:
                if total_bytes <= MAX_CACHE_BYTES:
                    break
                shutil.rmtree(d, ignore_errors=True)
                total_bytes -= sz

    # ---------------------------------------------------------------- search
    async def find(
        self,
        key: str,
        query: str,
        *,
        top: int = 3,
        refine: bool = True,
        chat_id: Optional[int] = None,
        audio_model: Optional[str] = None,
    ) -> dict[str, Any]:
        st = await self.status(key, chat_id=chat_id)
        if not st.get("ok"):
            return st
        if st["status"] != "done":
            return {"ok": False, "error": f"индексация ещё идёт: {st['status']} {st['chunks_done']}/{st['chunks_total']}"}
        cur = await self.db.ro_conn.execute(
            "SELECT seg_idx, seg_start, seg_end, text FROM media_transcripts WHERE source_key = ? ORDER BY seg_idx", (key,)
        )
        segs = [dict(r) for r in await cur.fetchall()]
        per_seg_cap = max(800, min(6000, MAX_FIND_PROMPT_CHARS // max(1, len(segs))))
        body = "\n\n".join(
            f"[кусок {s['seg_idx']} | {fmt_ts(s['seg_start'])}–{fmt_ts(s['seg_end'])}]\n{s['text'][:per_seg_cap]}"
            for s in segs
        )[:MAX_FIND_PROMPT_CHARS]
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
                await self._refine(key, out[0], query, audio_model=audio_model)
            except Exception as e:
                log.debug("refine failed %s: %s", key, e)
        for it in out:
            it["start_ts"] = fmt_ts(it["start"])
            it["end_ts"] = fmt_ts(it["end"])
            it["link"] = _with_timecode(str(st.get("url") or ""), it["start"])
        return {"ok": True, "source_key": key, "title": st.get("title", ""), "moments": out}

    async def _refine(self, key: str, item: dict[str, Any], query: str, *, audio_model: Optional[str] = None) -> None:
        """Narrow a 10-minute hit to ~1 minute: re-transcribe that slice minute by minute and ask again."""
        seg_file = self.cache_dir / key / "seg" / f"s{int(item['seg_idx']):04d}.ogg"
        if not seg_file.is_file():
            return
        sub_dir = self.cache_dir / key / f"sub{int(item['seg_idx'])}"
        sub_dir.mkdir(exist_ok=True)
        code, _ = await _run(
            ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-nostats", "-y", "-i", str(seg_file),
             "-c", "copy", "-f", "segment", "-segment_time", str(REFINE_SEC), str(sub_dir / "m%03d.ogg")],
            timeout=180,
        )
        subs = sorted(sub_dir.glob("m*.ogg"))
        if code != 0 or not subs:
            return
        sem = asyncio.Semaphore(5)

        async def _tr(p: Path) -> str:
            async with sem:
                try:
                    raw_m = await asyncio.to_thread(p.read_bytes)
                    kw = {"mime_type": "audio/ogg"}
                    if audio_model:
                        kw["model"] = audio_model
                    return (await self.llm.transcribe_audio(raw_m, **kw) or "").strip()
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
    async def clip(
        self,
        key: str,
        start: float,
        end: float,
        dest: Path,
        *,
        chat_id: int = 0,
        client: Any = None,
        write_fn: Optional[Callable[[bytes], Any]] = None,
    ) -> dict[str, Any]:
        """Cut [start, end] (≤90s) as an MP4 ≤720p via host-private temp file, then write safely to `dest`."""
        st = await self.status(key, chat_id=(int(chat_id) if chat_id else None))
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
                target_cid = int(chat_id) if chat_id else int(st.get("chat_id") or 0)
                m = await client.get_messages(target_cid, ids=int(src.lstrip("#")))
                if not m or not m.media:
                    return {"ok": False, "error": f"исходное сообщение {src} удалено или без медиа"}
                dl_p = await client.download_media(m, file=str(work / "source"))
                if not dl_p:
                    return {"ok": False, "error": "не удалось скачать исходное видео из чата"}
                local = Path(dl_p)
            in_args = ["-ss", f"{start:.2f}", "-to", f"{end:.2f}", "-i", str(local)]
        else:
            try:
                await assert_public_url(src)
            except SSRFError as e:
                return {"ok": False, "error": f"URL заблокирован защитой от SSRF: {e}"}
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
                    "max_filesize": MAX_CLIP_DOWNLOAD_BYTES,
                }
                with yt_dlp.YoutubeDL(opts) as ydl:
                    ydl.download([src])
                got = sorted(work.glob(part.name + ".*"))
                if not got:
                    raise RuntimeError("yt-dlp не скачал фрагмент")
                return got[0]

            try:
                local = await asyncio.wait_for(asyncio.to_thread(_dl_section), timeout=YTDLP_CLIP_TIMEOUT_SEC)
            except Exception as e:
                return {"ok": False, "error": f"скачивание фрагмента: {str(e)[:200]}"}
            in_args = ["-i", str(local)]
        out_tmp = work / f"out_{uuid.uuid4().hex[:8]}.mp4"
        try:
            code, out = await _run(
                ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-nostats", "-y",
                 *in_args, "-vf", "scale='min(1280,iw)':-2", "-c:v", "libx264", "-preset", "veryfast",
                 "-crf", "28", "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart",
                 "-fs", str(45 * 1024 * 1024), str(out_tmp)],
                timeout=FFMPEG_CLIP_TIMEOUT_SEC,
            )
            if code != 0 or not out_tmp.is_file():
                return {"ok": False, "error": f"ffmpeg: {out[-300:]}"}
            sz = out_tmp.stat().st_size
            if sz > MAX_CLIP_BYTES:
                return {"ok": False, "error": f"клип слишком большой ({sz // (1024 * 1024)} МБ)"}
            raw_clip = await asyncio.to_thread(out_tmp.read_bytes)
            if write_fn is not None:
                write_fn(raw_clip)
            else:
                dest.parent.mkdir(parents=True, exist_ok=True)
                await asyncio.to_thread(dest.write_bytes, raw_clip)
            return {"ok": True, "path": dest, "start_ts": fmt_ts(start), "end_ts": fmt_ts(end), "bytes": len(raw_clip)}
        finally:
            out_tmp.unlink(missing_ok=True)


def _parse_json_list(txt: str) -> list[dict[str, Any]]:
    m = re.search(r"\[.*\]", txt or "", re.S)
    if not m:
        return []
    try:
        v = json.loads(m.group(0))
    except json.JSONDecodeError:
        return []
    return [x for x in v if isinstance(x, dict)] if isinstance(v, list) else []
