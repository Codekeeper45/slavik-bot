"""Word clips from the TosterScript archive for mashups: pick, cut exactly, check by ear, voice the gaps.

One call (`prepare_word_clips`, sandbox `fetch_archive_words`) turns a phrase or a dialogue into ready MP4 clips,
one per word, in the right order:

1. Candidates per word come from `TosterArchive.words` (forced-alignment cut points when the video has them,
   ranked by clean sides, bubble attribution, no music under the word, different videos).
2. For each candidate only the word's audio is fetched straight from the YouTube stream (the stream URL is
   resolved once per video and kept for hours, the cut is an ffmpeg range read: ~2 s instead of ~20 s per
   yt-dlp fragment), and heard by Gemini STT. A clip that carries a piece of the next or previous word is
   trimmed and heard again; one that cuts the word short is widened. The first clean one wins, else the best.
3. The video of the winners is cut the same way, all words in parallel.
4. Words the speaker never said are voiced by TTS in the character's own Fish voice (whole runs of missing
   words at once, so they sound like speech), over a still frame of that character from the archive.
Nothing here labels the result as a montage: it is a meme format and everyone knows it (Owner 07.12).

07.12 measurements behind it: caption-time cuts were heard as exactly the word in 5 of 30 words, aligned cuts in
12 of 30 and in 22 of 30 with the word whole; the ear check takes care of the rest.
"""
from __future__ import annotations

import asyncio
import difflib
import io
import logging
import re
import shutil
import tempfile
import time
import uuid
import wave
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

import numpy as np

log = logging.getLogger("slavik.archive_clips")

STREAM_TTL = 3 * 3600.0
RESOLVE_PARALLEL = 6
CUT_PARALLEL = 6        # video cuts: mostly waiting on YouTube; the libx264 part is 0.3 s of 480p
HEAR_PARALLEL = 10      # audio cuts + STT: network-bound
CANDIDATES = 3
CLIP_HEIGHT = 480
CACHE_MAX_BYTES = 1_500_000_000      # Kubik's disk is 90% full (07.12): keep word clips under 1.5 GB
CHECK_PROMPT = ("Это короткий кусок русской речи. Запиши дословно всё, что слышно, включая обрывки слогов в начале "
                "и конце (обрывок пиши с дефисом, например «-ка» или «мн-»). Только текст, без пояснений. "
                "Если речи нет, верни пустую строку.")
_TOKEN_RE = re.compile(r"[0-9a-zа-яё]+", re.I)
_streams: dict[str, tuple[float, dict[str, Any]]] = {}
_resolve_locks: dict[str, asyncio.Lock] = {}


def _norm(s: str) -> str:
    return (s or "").lower().replace("ё", "е")


def _close(a: str, b: str) -> bool:
    return a == b or (len(a) >= 3 and difflib.SequenceMatcher(None, a, b).ratio() >= 0.8)


def heard_verdict(target: str, heard: str) -> str:
    """How a word clip sounds: exact | tail (a piece of the next word after it) | head (of the previous one
    before it) | both | cut_head / cut_tail (the word itself is clipped) | silent | miss."""
    t = _norm(target)
    raw = [x for x in re.split(r"[^0-9a-zа-яё-]+", _norm(heard)) if x.strip("-")]
    if not raw:
        return "silent"
    toks = [x.strip("-") for x in raw]
    hit = [i for i, x in enumerate(toks) if _close(x, t)]
    if hit:
        i = hit[0]
        before, after = i > 0, i < len(toks) - 1
        if not before and not after:
            if raw[i].startswith("-"):
                return "cut_head"
            if raw[i].endswith("-"):
                return "cut_tail"
            x = toks[i]
            if len(x) >= len(t) + 2 and x.endswith(t):
                return "head"        # «задонат» for «донат»: the previous word's end glued on
            if len(x) >= len(t) + 2 and x.startswith(t):
                return "tail"
            # «горяч» for «горячий», «чина» for «мужчина»: the word itself is clipped, not exact (08.12, #763064:
            # unstressed endings went quiet and the clip still passed)
            if len(x) <= len(t) - 2 and t.startswith(x):
                return "cut_tail"
            if len(x) <= len(t) - 2 and t.endswith(x):
                return "cut_head"
            return "exact"
        return "both" if before and after else ("head" if before else "tail")
    if len(t) <= 2 and toks[0].startswith(t) and len(toks[0]) > len(t):
        return "tail"        # «в» + «од…» heard as one word «вод»/«вас»: the next word glued on
    for i, x in enumerate(raw):
        core = x.strip("-")
        if len(core) >= 2 and x.startswith("-") and (t.endswith(core) or _close(core, t[-len(core):])):
            return "cut_head"
        if len(core) >= 2 and x.endswith("-") and (t.startswith(core) or _close(core, t[:len(core)])):
            return "cut_tail"
    if len(toks) == 1 and len(toks[0]) >= 3:       # no hyphen, but plainly a piece of the word
        if t.endswith(toks[0]):
            return "cut_head"
        if t.startswith(toks[0]):
            return "cut_tail"
    return "miss"


_RANK = {"exact": 0, "tail": 1, "head": 1, "both": 2, "cut_tail": 3, "cut_head": 3, "unchecked": 4, "miss": 5,
         "silent": 6}


def _hdr(fmt: dict[str, Any]) -> str:
    return "".join(f"{k}: {v}\r\n" for k, v in (fmt.get("http_headers") or {}).items())


async def _run(cmd: list[str], timeout: float = 60.0) -> bool:
    proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.DEVNULL,
                                                stderr=asyncio.subprocess.PIPE)
    try:
        _, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        return False
    if proc.returncode != 0:
        log.debug("ffmpeg failed: %s", (err or b"")[-300:])
    return proc.returncode == 0


async def resolve_streams(video_id: str) -> dict[str, Any]:
    """Direct ≤480p H.264 video and m4a audio stream URLs of a YouTube video, cached for hours."""
    now = time.monotonic()
    hit = _streams.get(video_id)
    if hit and hit[0] > now:
        return hit[1]
    lock = _resolve_locks.setdefault(video_id, asyncio.Lock())
    async with lock:
        hit = _streams.get(video_id)
        if hit and hit[0] > time.monotonic():
            return hit[1]
        import yt_dlp

        from .video_studio import _ytdlp_studio_opts

        def _sync(clients: Optional[list[str]]) -> dict[str, Any]:
            opts = _ytdlp_studio_opts("/tmp/unused.%(ext)s", max_height=CLIP_HEIGHT, yt_clients=clients)
            opts.pop("max_filesize", None)
            opts["format"] = (f"bv*[height<={CLIP_HEIGHT}][vcodec^=avc1]+ba[ext=m4a]/"
                              f"bv*[height<={CLIP_HEIGHT}]+ba/b[height<={CLIP_HEIGHT}]")
            with yt_dlp.YoutubeDL(opts) as y:
                info = y.extract_info(f"https://youtu.be/{video_id}", download=False) or {}
            rf = info.get("requested_formats") or [info]
            v = next((f for f in rf if (f.get("vcodec") or "none") != "none"), rf[0])
            a = next((f for f in rf if (f.get("acodec") or "none") != "none"), rf[-1])
            if v.get("url") == a.get("url"):
                # a progressive file (itag 18 from android/ios): seeking 2 h into it hangs for minutes (07.12)
                raise RuntimeError("only a progressive format")
            return {"video": {"url": v["url"], "http_headers": v.get("http_headers") or {}},
                    "audio": {"url": a["url"], "http_headers": a.get("http_headers") or {}}}

        last: Exception | None = None
        # (android/ios give only progressive itag 18, which is rejected above: no point asking them)
        for clients in (None, None, ["web"]):
            try:
                got = await asyncio.wait_for(asyncio.to_thread(_sync, clients), timeout=20.0)
                _streams[video_id] = (time.monotonic() + STREAM_TTL, got)
                return got
            except Exception as e:  # noqa: BLE001 - next client profile
                last = e
        raise RuntimeError(f"YouTube {video_id}: {type(last).__name__}: {str(last)[:160]}")


async def cut_audio_wav(video_id: str, start: float, end: float, pad: bool = True) -> bytes:
    """16 kHz mono WAV of [start, end] with 0.3 s of silence around it (STT hears short clips better so)."""
    s = await resolve_streams(video_id)
    a = s["audio"]
    with tempfile.TemporaryDirectory(prefix="aw_") as td:
        raw = Path(td) / "a.raw"
        ok = await _run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-headers", _hdr(a), "-ss", f"{start:.3f}",
                         "-i", a["url"], "-t", f"{max(0.05, end - start):.3f}", "-ac", "1", "-ar", "16000",
                         "-f", "s16le", str(raw)], timeout=20)
        if not ok or not raw.is_file():
            return b""
        pcm = raw.read_bytes()
    pad_b = b"\x00\x00" * 4800 if pad else b""
    bio = io.BytesIO()
    with wave.open(bio, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(pad_b + pcm + pad_b)
    return bio.getvalue()


async def cut_video(video_id: str, start: float, end: float, dst: Path) -> bool:
    s = await resolve_streams(video_id)
    v, a = s["video"], s["audio"]
    dur = max(0.08, end - start)
    return await _run(["ffmpeg", "-nostdin", "-v", "error", "-y",
                       # -t on each INPUT: areverse (the fade-out) waits for its input's end, and with an output -t
                       # it read the whole 3-hour audio stream (07.12: every cut timed out on Kubik)
                       "-headers", _hdr(v), "-ss", f"{start:.3f}", "-t", f"{dur:.3f}", "-i", v["url"],
                       "-headers", _hdr(a), "-ss", f"{start:.3f}", "-t", f"{dur:.3f}", "-i", a["url"],
                       "-t", f"{dur:.3f}", "-map", "0:v:0", "-map", "1:a:0",
                       "-vf", f"scale=-2:{CLIP_HEIGHT},fps=30,setsar=1",
                       "-af", "afade=t=in:d=0.008,areverse,afade=t=in:d=0.012,areverse",
                       "-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-pix_fmt", "yuv420p",
                       "-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "160k", "-movflags", "+faststart",
                       str(dst)], timeout=45)


async def still_frame(video_id: str, at: float, dst: Path) -> bool:
    s = await resolve_streams(video_id)
    v = s["video"]
    return await _run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-headers", _hdr(v), "-ss", f"{at:.3f}",
                       "-i", v["url"], "-frames:v", "1", "-vf", f"scale=-2:{CLIP_HEIGHT}", str(dst)], timeout=40)


def _trim_cache(cache: Path) -> None:
    files = sorted((p for p in cache.glob("*.mp4") if p.is_file()), key=lambda p: p.stat().st_atime)
    total = sum(p.stat().st_size for p in files)
    for p in files:
        if total <= CACHE_MAX_BYTES:
            break
        total -= p.stat().st_size
        p.unlink(missing_ok=True)


LOCATE_BEFORE = 1.0      # s of audio before the caption start sent to the word-timestamp STT
LOCATE_LEN = 2.4
TAIL_EXTEND = True     # energy-based end extension after the STT end (08.12)


# A locator: (word-timestamp STT call, trim into its start, trim into its end). Measured 08.12 on 30 words by ear
# (exact / with a piece of a neighbour / miss): Fish free trimmed 40 ms 19/0/5 (+4 not found), Scribe trimmed
# 20 ms 18/0/9; forced alignment on the laptop 17/6/6, caption times 9/12/7. Both STTs mark words a bit wide.
Locator = tuple[Callable[[bytes], Awaitable[list[dict[str, Any]]]], float, float]


def _tail_extend(window: bytes, end_rel: float, next_start_rel: Optional[float], max_ext: float = 0.06) -> float:
    """Unstressed Russian endings are quiet and word-timestamp STTs end words early («свадьб-»): move the end
    forward while the sound stays clearly above the window's noise floor, never into the next word."""
    if not window:
        return end_rel
    try:
        with wave.open(io.BytesIO(window), "rb") as w:
            sr = w.getframerate()
            x = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype(np.float32) / 32768.0
    except Exception:  # noqa: BLE001
        return end_rel
    hop = max(1, int(sr * 0.01))
    n = len(x) // hop
    if n < 10:
        return end_rel
    db = 20 * np.log10(np.sqrt(np.mean(x[: n * hop].reshape(n, hop) ** 2, axis=1)) + 1e-6)
    floor = float(np.percentile(db, 15))
    limit = end_rel + max_ext
    if next_start_rel is not None:
        limit = min(limit, next_start_rel - 0.01)
    t = end_rel
    while t + 0.01 <= limit:
        k = int(t / 0.01)
        if k >= n or db[k] < floor + 9.0:
            break
        t += 0.01
    return max(end_rel, t)


async def _locate(word: str, cd: dict[str, Any], locators: Any,
                  sem: asyncio.Semaphore) -> tuple[Optional[tuple[float, float]], float, bytes]:
    """(bounds or None, window start, window WAV without padding)."""
    if callable(locators):
        locators = [(locators, 0.0, 0.0)]
    elif isinstance(locators, tuple):
        locators = [locators]
    a = max(0.0, float(cd["start_sec"]) - LOCATE_BEFORE)
    async with sem:
        try:
            wav = await cut_audio_wav(cd["video_id"], a, a + LOCATE_LEN, pad=False)
        except Exception as e:  # noqa: BLE001
            log.info("locate %s %s: %s", word, cd["video_id"], e)
            return None, a, b""
    if not wav:
        return None, a, b""
    t = _norm(word)
    near = float(cd["start_sec"]) - a
    for fn, trim_s, trim_e in locators:
        try:
            words = await fn(wav)
        except Exception as e:  # noqa: BLE001
            log.info("locate %s: %s", word, type(e).__name__)
            continue
        hits = [w for w in words if _close(_norm(str(w.get("word") or "")).strip(".,!?…-—«»\"'"), t)]
        if not hits:
            continue
        w = min(hits, key=lambda x: abs(float(x["start"]) - near))
        w_s, w_e = float(w["start"]), float(w["end"])
        k = min(1.0, 0.15 * (w_e - w_s) / max(1e-3, trim_s, trim_e))   # «я», «в»: 2x40 ms ate half the word (08.12)
        later = [float(x["start"]) for x in words if float(x.get("start") or 0) > w_s + 0.02]
        e_rel = _tail_extend(wav, w_e - trim_e * k, min(later) if later else None) if TAIL_EXTEND else w_e - trim_e * k
        s0, e0 = a + w_s + trim_s * k, a + e_rel
        if 0.05 <= e0 - s0 <= 2.5:
            return (s0, e0), a, wav
    return None, a, wav


async def locate_word(word: str, cd: dict[str, Any], locators: "list[Locator] | Locator | Callable[..., Any]",
                      sem: asyncio.Semaphore) -> Optional[tuple[float, float]]:
    """Exact [start, end] of `word` near a caption-timed occurrence, from word timestamps of a 2.4 s window.
    On demand, for only the words a mashup needs: no local model and no laptop (Owner 08.12: the laptop is not
    always on, Kubik must not run models). Locators are tried in order until one hears the word."""
    return (await _locate(word, cd, locators, sem))[0]


def _slice_wav(window: bytes, a: float, st: float, en: float) -> bytes:
    """[st, en] out of a 16 kHz mono window WAV that starts at `a`, padded with 0.3 s of silence; b'' if outside."""
    if not window or st < a - 1e-3 or en > a + LOCATE_LEN + 1e-3:
        return b""
    with wave.open(io.BytesIO(window), "rb") as w:
        sr = w.getframerate()
        pcm = w.readframes(w.getnframes())
    i, j = int((st - a) * sr) * 2, int((en - a) * sr) * 2
    seg = pcm[max(0, i):max(0, j)]
    if len(seg) < 400:
        return b""
    pad = b"\x00\x00" * (sr * 3 // 10)
    bio = io.BytesIO()
    with wave.open(bio, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(pad + seg + pad)
    return bio.getvalue()


async def _hear_candidate(word: str, cd: dict[str, Any], stt: Callable[[bytes], Awaitable[str]],
                          sem: asyncio.Semaphore, locate: Any,
                          located: "Optional[asyncio.Task[tuple[Optional[tuple[float, float]], float, bytes]]]" = None,
                          ) -> dict[str, Any]:
    st, en = float(cd["start_sec"]), float(cd["end_sec"])
    window, a = b"", 0.0
    if located is not None or (locate is not None and not cd.get("aligned")):
        bounds, a, window = await (located if located is not None else _locate(word, cd, locate, sem))
        if bounds:
            st, en = bounds
    verdict, heard = "miss", ""
    tried: list[tuple[str, str, float, float]] = []
    for attempt in range(2):
        wav = _slice_wav(window, a, st, en)          # no second trip to YouTube when the window covers it
        async with sem:
            try:
                if not wav:
                    wav = await cut_audio_wav(cd["video_id"], st, en)
                heard = (await stt(wav)) if wav else ""
            except Exception as e:  # noqa: BLE001 - stream gone or STT down: try the next occurrence
                log.info("word check %s %s: %s", word, cd["video_id"], e)
                heard = ""
                wav = b""
        if not wav:
            verdict = "miss"
            break
        verdict = heard_verdict(word, heard)
        tried.append((verdict, heard, st, en))
        if verdict == "exact" or attempt == 1:
            break
        if verdict in ("tail", "both"):
            en -= 0.07
        if verdict in ("head", "both"):
            st += 0.05
        # a clipped word is widened by about as many letters as were not heard (0.065 s a letter, as guessed)
        lost = max(1, len(_norm(word)) - max((len(x) for x in re.findall(r"[0-9a-zа-яё]+", _norm(heard))), default=0))
        if verdict == "cut_tail":
            en += min(0.25, 0.02 + 0.065 * lost)
        if verdict == "cut_head":
            st -= min(0.2, 0.02 + 0.05 * lost)
        if verdict in ("miss", "silent") or en - st < 0.08:
            break
    if tried:            # a trim that made it worse is undone
        verdict, heard, st, en = min(tried, key=lambda x: _RANK[x[0]])
    return {**cd, "cut": [round(st, 3), round(en, 3)], "heard": heard, "check": verdict}


async def pick_clip(word: str, cands: list[dict[str, Any]], stt: Optional[Callable[[bytes], Awaitable[str]]],
                    sem: asyncio.Semaphore,
                    locate: Any = None,
                    ) -> Optional[dict[str, Any]]:
    """Hear the best occurrence of `word`; only if it is not clean, the next ones together. Best one wins."""
    cands = cands[:CANDIDATES]
    if not cands:
        return None
    if stt is None:
        cd = cands[0]
        st, en = float(cd["start_sec"]), float(cd["end_sec"])
        if locate is not None and not cd.get("aligned"):
            got_loc = await locate_word(word, cd, locate, sem)
            if got_loc:
                st, en = got_loc
        return {**cd, "cut": [st, en], "heard": "", "check": "unchecked"}
    # the runner-up's window is cut and located while the first one is heard (YouTube + a free STT, no ear
    # check yet): a miss then costs one ear check instead of cut + locate + ear check (08.12, ~5 s per word)
    spec: Optional[asyncio.Task[Any]] = None
    if len(cands) > 1 and locate is not None and not cands[1].get("aligned"):
        spec = asyncio.create_task(_locate(word, cands[1], locate, sem))
    try:
        first = await _hear_candidate(word, cands[0], stt, sem, locate)
        if first["check"] == "exact" or len(cands) == 1:
            return first
        rest = await asyncio.gather(_hear_candidate(word, cands[1], stt, sem, locate, located=spec),
                                    *(_hear_candidate(word, cd, stt, sem, locate) for cd in cands[2:]))
        spec = None
        return min([first, *rest], key=lambda g: _RANK[g["check"]])     # stable: earlier (better ranked) wins ties
    finally:
        if spec is not None and not spec.done():
            spec.cancel()


def _plan_tokens(lines: list[dict[str, str]]) -> list[dict[str, Any]]:
    out = []
    for li, ln in enumerate(lines):
        for raw in _TOKEN_RE.findall(str(ln.get("text") or "")):
            out.append({"line": li, "speaker": str(ln.get("speaker") or "").strip(), "word": raw,
                        "norm": _norm(raw), "line_text": str(ln.get("text") or "").strip()})
    return out


WORD_TIME_LOCATORS = (("fish-audio/transcribe-2-pro:free", 0.04), ("elevenlabs/scribe-v2", 0.02))


def make_hooks(llm: Any, fish: Any = None) -> dict[str, Any]:
    """stt / tts / locate callables for prepare_word_clips, the same for the bot and for scripts/mashup_bench.py."""
    from .fish_voice import resolve_fish_character_voice

    async def stt(wav: bytes) -> str:
        return await llm.hear_clip(wav, CHECK_PROMPT)

    async def tts(text: str, speaker: str) -> bytes:
        vid = resolve_fish_character_voice(speaker)
        if not vid and fish is not None and getattr(fish, "available", True):
            hits = await fish.search(query=speaker, language="ru", limit=1)
            vid = hits[0]["voice_id"] if hits else ""
        return await llm.synthesize_voice_ogg(text, provider="fish", voice=vid) if vid else b""

    def _loc(model: str) -> Callable[[bytes], Awaitable[list[dict[str, Any]]]]:
        return lambda w: llm.word_times(w, model=model)

    locate = [(_loc(m), trim, trim) for m, trim in WORD_TIME_LOCATORS]
    return {"stt": stt, "tts": tts, "locate": locate}


async def prepare_word_clips(
    arch: Any,
    lines: list[dict[str, str]],
    *,
    write: Callable[[str, bytes], str],
    stt: Optional[Callable[[bytes], Awaitable[str]]],
    tts: Optional[Callable[[str, str], Awaitable[bytes]]],
    cache_dir: Path,
    locate: Any = None,
    tts_fill: bool = True,
    deadline_s: float = 150.0,
) -> dict[str, Any]:
    """lines: [{"speaker": "Мистраль", "text": "Хризоблеск крутая?"}, ...] -> ordered clips in /workspace.

    write(name, data) puts a file into the chat's workspace and returns its /workspace path; stt(wav) -> text;
    tts(text, speaker) -> audio bytes in the character's voice (None: no TTS)."""
    t0 = time.monotonic()
    toks = _plan_tokens(lines)
    if not toks:
        return {"ok": False, "error": "пустой текст: передай lines=[{speaker, text}] или text + speaker"}
    cache = Path(cache_dir) / "archive_words"
    cache.mkdir(parents=True, exist_ok=True)
    sem = asyncio.Semaphore(CUT_PARALLEL)
    hear_sem = asyncio.Semaphore(HEAR_PARALLEL)
    res_sem = asyncio.Semaphore(RESOLVE_PARALLEL)

    phases: dict[str, float] = {}
    t_ph = time.monotonic()

    def _phase(name: str) -> None:
        nonlocal t_ph
        now = time.monotonic()
        phases[name] = round(now - t_ph, 1)
        t_ph = now

    # 1. candidates for every word of every speaker (one archive call per line)
    by_line: dict[int, dict[str, Any]] = {}
    for li, ln in enumerate(lines):
        if not str(ln.get("text") or "").strip():
            continue
        by_line[li] = await asyncio.to_thread(arch.words, str(ln.get("text")), speaker=str(ln.get("speaker") or ""),
                                              limit=CANDIDATES + 2)
    for tk in toks:
        r = by_line.get(tk["line"]) or {}
        tk["cands"] = list((r.get("words") or {}).get(tk["norm"]) or [])
        tk["near"] = [f.get("form") for f in ((r.get("near_forms") or {}).get(tk["norm"]) or [])]

    # fewer distinct videos = fewer 6 s stream lookups: among near-equal occurrences prefer a video other words of
    # the phrase also come from
    vid_words: dict[str, set[int]] = {}
    for i, tk in enumerate(toks):
        for c in tk["cands"]:
            vid_words.setdefault(c["video_id"], set()).add(i)
    for i, tk in enumerate(toks):
        tk["cands"].sort(key=lambda c: -(float(c.get("quality") or 0.0)
                                         + 0.35 * min(3, len(vid_words.get(c["video_id"], set()) - {i}))))
    _phase("archive")
    # warm the stream URLs of the first choices only; later candidates resolve on demand
    vids = list(dict.fromkeys(tk["cands"][0]["video_id"] for tk in toks if tk["cands"]))

    async def _warm(v: str) -> None:
        async with res_sem:
            try:
                await resolve_streams(v)
            except Exception as e:  # noqa: BLE001
                log.info("resolve %s: %s", v, e)
    # no barrier: the word checks start at once and wait only for their own video's lookup (shared, locked)
    warm = [asyncio.create_task(_warm(v)) for v in vids]

    # 2-4 as a pipeline: each word's video is cut as soon as it is chosen; the missing words are voiced while the
    # cuts run (08.12: hear -> cut -> TTS one after another cost ~30-60 s of waiting)
    async def _choose(tk: dict[str, Any]) -> None:
        tk["pick"] = await pick_clip(tk["word"], tk["cands"], stt, hear_sem, locate) if tk["cands"] else None
        p = tk["pick"]
        # «miss» on every occurrence: the character's voice via TTS. An empty hearing («silent») is far more often the
        # STT giving up on a 0.3 s clip than a silent aligned cut: keep the archive clip then.
        if p and p["check"] == "miss":
            tk["pick"] = None

    async def _cut(i: int, tk: dict[str, Any], chosen: "asyncio.Task[None]") -> None:
        await chosen
        p = tk.get("pick")
        if not p:
            return
        st, en = p["cut"]
        key = f"{p['video_id']}_{int(st * 1000)}_{int(en * 1000)}.mp4"
        cp = cache / key
        if not cp.is_file():
            async with sem:
                ok = await cut_video(p["video_id"], st, en, cp)
            if not ok or not cp.is_file() or cp.stat().st_size < 1000:
                cp.unlink(missing_ok=True)
                tk["pick"] = None
                tk["cut_failed"] = True
                return
        try:
            cp.touch()
        except OSError:
            pass
        tk["file"] = write(f"aw_{i:02d}_{uuid.uuid4().hex[:4]}.mp4", cp.read_bytes())

    chose = [asyncio.create_task(_choose(tk)) for tk in toks]
    cuts = [asyncio.create_task(_cut(i, tk, chose[i])) for i, tk in enumerate(toks)]
    await asyncio.gather(*chose)
    await asyncio.gather(*warm)
    _phase("streams_hear")

    tts_used: list[str] = []

    def _runs(need: Callable[[dict[str, Any]], bool]) -> list[list[int]]:
        out: list[list[int]] = []
        for i, tk in enumerate(toks):
            if not need(tk):
                continue
            if out and out[-1][-1] == i - 1 and toks[out[-1][-1]]["line"] == tk["line"]:
                out[-1].append(i)
            else:
                out.append([i])
        return out

    async def _voice(run: list[int]) -> None:
        tk0 = toks[run[0]]
        phrase = " ".join(toks[i]["word"] for i in run)
        if not (tts_fill and tts):       # no deadline here: a voiced word beats a hole (always a result, 07.12)
            return
        try:
            audio = await tts(phrase, tk0["speaker"])
        except Exception as e:  # noqa: BLE001
            log.info("tts %s: %s", phrase, e)
            audio = b""
        if not audio:
            return
        # a still of the same speaker: one of their chosen words in this montage, else any line of theirs
        same = [toks[j] for j in range(len(toks)) if toks[j].get("pick") and toks[j]["speaker"] == tk0["speaker"]]
        frame_src = same[0]["pick"] if same else None
        with tempfile.TemporaryDirectory(prefix="awt_") as td:
            tdp = Path(td)
            img = tdp / "f.jpg"
            got = False
            if frame_src:
                got = await still_frame(frame_src["video_id"], float(frame_src["cut"][0]) + 0.05, img)
            if not got:
                spot = await asyncio.to_thread(_speaker_spot, arch, tk0["speaker"])
                if spot:
                    got = await still_frame(spot[0], spot[1], img)
            aud = tdp / "t.bin"
            aud.write_bytes(audio)
            out = tdp / "o.mp4"
            vin = ["-loop", "1", "-i", str(img)] if got else ["-f", "lavfi", "-i", f"color=c=black:s=854x{CLIP_HEIGHT}"]
            ok = await _run(["ffmpeg", "-nostdin", "-v", "error", "-y", *vin, "-i", str(aud),
                             "-af", "silenceremove=start_periods=1:start_threshold=-45dB:stop_periods=-1:"
                                    "stop_threshold=-45dB:stop_duration=0.15,afade=t=in:d=0.01",
                             "-vf", f"scale=-2:{CLIP_HEIGHT},fps=30,setsar=1,format=yuv420p", "-shortest",
                             "-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-c:a", "aac", "-ar", "48000",
                             "-ac", "2", "-b:a", "160k", "-movflags", "+faststart", str(out)], timeout=60)
            if not ok:
                return
            path = write(f"aw_{run[0]:02d}_tts_{uuid.uuid4().hex[:4]}.mp4", out.read_bytes())
        toks[run[0]]["file"] = path
        toks[run[0]]["tts_phrase"] = phrase
        for i in run[1:]:
            toks[i]["merged_into"] = run[0]
        tts_used.append(phrase)

    # words with no usable occurrence are known now: voice them while the chosen ones are being cut
    await asyncio.gather(*(_voice(r) for r in _runs(lambda tk: not tk.get("pick"))), *cuts)
    # a cut that failed after the pick leaves a hole: voice those too
    late = _runs(lambda tk: tk.get("cut_failed") and not tk.get("file") and tk.get("merged_into") is None)
    if late:
        await asyncio.gather(*(_voice(r) for r in late))
    tts_used.sort(key=lambda ph: next((i for i, tk in enumerate(toks) if tk.get("tts_phrase") == ph), 0))
    _phase("video_tts")
    await asyncio.to_thread(_trim_cache, cache)

    clips: list[dict[str, Any]] = []
    missing: list[str] = []
    for tk in toks:
        if tk.get("merged_into") is not None:
            continue
        if not tk.get("file"):
            missing.append(tk["word"])
            continue
        p = tk.get("pick") or {}
        if tk.get("tts_phrase"):
            clips.append({"src": tk["file"], "word": tk["tts_phrase"], "line": tk["line_text"], "speaker": tk["speaker"],
                          "kind": "tts", "source_label": f"{tk['speaker']}"})
            continue
        clips.append({
            "src": tk["file"], "word": tk["word"], "line": tk["line_text"], "speaker": tk["speaker"], "kind": "archive",
            "video_id": p["video_id"], "video": p.get("video", ""), "at": p.get("at", ""), "link": p.get("link", ""),
            "heard": p.get("heard", ""), "check": p.get("check", ""), "cut": p.get("cut"),
            "source_label": f"{str(p.get('video') or '')[:26]} · {p.get('at', '')}",
        })
    checks: dict[str, int] = {}
    for c in clips:
        if c["kind"] == "archive":
            checks[c["check"]] = checks.get(c["check"], 0) + 1
    return {
        "ok": bool(clips),
        "clips": clips,
        "words_total": len(toks),
        "from_archive": sum(1 for c in clips if c["kind"] == "archive"),
        "voiced_by_tts": tts_used,
        "not_made": missing,
        "ear_check": checks,
        "elapsed_sec": round(time.monotonic() - t0, 1),
        "phases_sec": phases,
        "next": ("собери: build_sentence_mashup(clips=res['clips'], dst=...) — word/line/source_label уже есть; "
                 "для песни: build_song_mashup(clips=res['clips'], song_path=..., lyrics=...)"),
    }


def _speaker_spot(arch: Any, speaker: str) -> Optional[tuple[str, float]]:
    """(video_id, second) inside some bubble line of `speaker`, for a still frame."""
    import sqlite3
    from contextlib import closing
    with closing(sqlite3.connect(f"file:{arch.path}?mode=ro", uri=True, timeout=10)) as conn:
        names = arch._speaker_names(conn, speaker)
        if not names:
            return None
        ph = ",".join("?" for _ in names)
        r = conn.execute(f"SELECT video_id, start, end FROM utterances WHERE speaker IN ({ph}) AND source = 'bubble' "
                         "AND end - start > 3 ORDER BY random() LIMIT 1", names).fetchone()
    return (str(r[0]), float(r[1]) + 1.5) if r else None


_LRC_RE = re.compile(r"\[(\d+):(\d+(?:\.\d+)?)\]\s*(.*)")


async def fetch_synced_lyrics(title: str, artist: str = "") -> dict[str, Any]:
    """Line-timed lyrics from LRCLIB (free, no key): {"lines": [{"t", "text"}], "duration", "track", "artist"}."""
    import httpx
    q = " ".join(x for x in (artist.strip(), title.strip()) if x)
    if not q:
        return {"ok": False, "error": "нужно название песни"}
    # people name songs by their chorus («Счастье моё» is «Счастье»): try shorter titles too
    words_t = title.strip().split()
    queries = list(dict.fromkeys([q, *(" ".join(x for x in (artist.strip(), " ".join(words_t[:k])) if x)
                                      for k in range(len(words_t) - 1, 0, -1)), title.strip()]))
    items: list[Any] = []
    try:
        async with httpx.AsyncClient(timeout=15.0, headers={"User-Agent": "slavik-bot (lyrics for mashups)"}) as cl:
            for qq in queries[:4]:
                r = await cl.get("https://lrclib.net/api/search", params={"q": qq})
                got = r.json() if r.status_code == 200 else []
                if isinstance(got, list) and any(it.get("syncedLyrics") for it in got):
                    items = got
                    break
                items = items or (got if isinstance(got, list) else [])
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"LRCLIB: {type(e).__name__}"}
    a_low = _norm(artist)
    if a_low and isinstance(items, list):
        items.sort(key=lambda it: 0 if a_low in _norm(str(it.get("artistName") or "")) else 1)
    for it in items if isinstance(items, list) else []:
        lrc = str(it.get("syncedLyrics") or "")
        lines = []
        for ln in lrc.splitlines():
            m = _LRC_RE.match(ln.strip())
            if m and m.group(3).strip():
                lines.append({"t": round(int(m.group(1)) * 60 + float(m.group(2)), 2), "text": m.group(3).strip()})
        if lines:
            return {"ok": True, "track": it.get("trackName"), "artist": it.get("artistName"),
                    "duration": it.get("duration"), "lines": lines[:200],
                    "note": "время строк — для оригинального релиза; сверь длительность со своим треком и сдвинь"}
    plain = next((str(it.get("plainLyrics") or "") for it in items if isinstance(it, dict) and it.get("plainLyrics")), "")
    return {"ok": bool(plain), "lines": [], "plain": plain[:4000],
            "note": "нет текста с таймкодами: build_song_mashup без lyrics ставит слова по сетке долей"}


def have_tools() -> bool:
    return bool(shutil.which("ffmpeg"))
