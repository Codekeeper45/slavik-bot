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
import json
import logging
import re
import shutil
import tempfile
import threading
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
CANDIDATES_WIDE = 6     # second wave when the first 3 candidates all miss (08.12 #4708: Kimi had 81 «Гемини»)
CLIP_HEIGHT = 480
CACHE_MAX_BYTES = 1_500_000_000      # Kubik's disk is 90% full (07.12): keep word clips under 1.5 GB
CHECK_PROMPT = ("Это короткий кусок русской речи. Запиши дословно всё, что слышно, включая обрывки слогов в начале "
                "и конце (обрывок пиши с дефисом, например «-ка» или «мн-»). Только текст, без пояснений. "
                "Если речи нет, верни пустую строку.")
_TOKEN_RE = re.compile(r"[0-9a-zа-яё]+", re.I)
_CYR_RE = re.compile(r"[а-яё]", re.I)
_LATIN_RE = re.compile(r"^[a-z]{3,}$")
_COMMON_OPENERS = frozenset({
    "я", "ты", "он", "она", "оно", "мы", "вы", "они", "но", "не", "ни", "да", "нет", "это", "вот", "как", "что",
    "кто", "где", "все", "так", "там", "тут", "тоже", "просто", "очень", "тебя", "меня", "себя", "его", "ему",
    "ее", "их", "нам", "вам", "мне", "тебе", "если", "когда", "или", "для", "про", "при", "под", "над", "без",
})
_LAT_DIGRAPHS = (
    ("shch", "щ"), ("sch", "щ"), ("sh", "ш"), ("ch", "ч"), ("zh", "ж"), ("kh", "х"), ("ph", "ф"),
    ("th", "т"), ("ck", "к"), ("qu", "кв"), ("oo", "у"), ("ee", "и"), ("ea", "и"), ("ou", "ау"),
    ("ay", "ей"), ("ey", "ей"), ("yu", "ю"), ("ya", "я"), ("yo", "е"), ("ts", "ц"),
)
_LAT_MAP = str.maketrans({
    "a": "а", "b": "б", "c": "к", "d": "д", "e": "е", "f": "ф", "g": "г", "h": "х", "i": "и",
    "j": "дж", "k": "к", "l": "л", "m": "м", "n": "н", "o": "о", "p": "п", "q": "к", "r": "р",
    "s": "с", "t": "т", "u": "у", "v": "в", "w": "в", "x": "кс", "y": "и", "z": "з",
})


def _latin_to_cyrillic_candidates(word: str) -> list[str]:
    """Phonetic Russian Cyrillic transliterations of an ASCII Latin token (e.g. Gemini->гемини, Hurt->харт, Alone->алон)."""
    w = (word or "").strip().lower()
    if not _LATIN_RE.match(w):
        return []
    out: list[str] = []

    def _tr(src: str, *, ur_ar: bool = False, soft_c: bool = False) -> str:
        s = src
        if ur_ar:
            s = s.replace("ur", "ar")
        if soft_c:
            s = re.sub(r"c(?=[eiy])", "s", s)
        for dg, rep in _LAT_DIGRAPHS:
            s = s.replace(dg, rep)
        # Letter-by-letter for remaining ASCII chars
        return s.translate(_LAT_MAP)

    bases = [w]
    if len(w) >= 4 and w.endswith("e") and w[-2] not in "aeiouy":
        bases.append(w[:-1])  # silent English final 'e' (alone -> alon -> алон/элон)
    for b in bases:
        for ur_ar, soft_c in ((False, False), (True, True)):
            c = _tr(b, ur_ar=ur_ar, soft_c=soft_c)
            if c and c not in out:
                out.append(c)
            if c.startswith("а") and ("э" + c[1:]) not in out:
                out.append("э" + c[1:])
    return out[:4]


def _pick_name_near_form(raw_word: str, near_forms: list[str]) -> str:
    """Resolve an inflected/typo proper name (e.g. 'Зафирия'->'зафирий', 'Тае'->'тая') to an exact archive form
    before falling back to TTS, without altering common Russian words or unrelated stems."""
    if not raw_word or not raw_word[0].isupper() or not near_forms:
        return ""
    w = _norm(raw_word)
    if len(w) < 3 or w in _COMMON_OPENERS or not _CYR_RE.search(w):
        return ""
    cands = [_norm(str(nf)) for nf in near_forms if nf]
    if len(w) == 3 and w[2] in "аяеуюиы":
        sibs = [nf for nf in cands if len(nf) == 3 and nf[:2] == w[:2] and nf[2] in "аяеуюиы" and nf != w]
        if sibs:
            # Prefer nominative (-а/-я) when picking a 3-letter name case variant (Тае -> Тая)
            nom = [nf for nf in sibs if nf[2] in "ая"]
            return nom[0] if nom else sibs[0]
        return ""
    if len(w) >= 4:
        for nf in cands:
            if len(nf) < 4 or nf == w or abs(len(nf) - len(w)) > 1:
                continue
            min_l = min(len(w), len(nf))
            pref = 0
            while pref < min_l and w[pref] == nf[pref]:
                pref += 1
            if pref >= max(3, min_l - 2) and difflib.SequenceMatcher(None, w, nf).ratio() >= 0.80:
                return nf
    return ""
_streams: dict[str, tuple[float, dict[str, Any]]] = {}
_resolve_locks: dict[str, asyncio.Lock] = {}
_resolve_sems: dict[int, asyncio.Semaphore] = {}
_CACHE_IO_LOCK = threading.Lock()


def _norm(s: str) -> str:
    return (s or "").lower().replace("ё", "е")


_RU_VOWEL_FOLD = str.maketrans("ое", "аи")


def _close(a: str, b: str) -> bool:
    if a == b:
        return True
    if len(a) >= 3 and difflib.SequenceMatcher(None, a, b).ratio() >= 0.8:
        return True
    # Russian unstressed vowel reduction (аканье о~а, иканье е~и): «Гимене» == «Гемини», «харашо» == «хорошо»
    if len(a) >= 5 and len(b) >= 5 and abs(len(a) - len(b)) <= 1:
        if a.translate(_RU_VOWEL_FOLD) == b.translate(_RU_VOWEL_FOLD):
            return True
    # Cyrillic <-> ASCII Latin brand/name match (e.g. «чатгпт» == «ChatGPT», «гемини» == «Gemini»)
    if _CYR_RE.search(a) and _LATIN_RE.match(b):
        if any(c == a or (len(a) >= 4 and difflib.SequenceMatcher(None, a, c).ratio() >= 0.85)
               for c in _latin_to_cyrillic_candidates(b)):
            return True
    if _CYR_RE.search(b) and _LATIN_RE.match(a):
        if any(c == b or (len(b) >= 4 and difflib.SequenceMatcher(None, b, c).ratio() >= 0.85)
               for c in _latin_to_cyrillic_candidates(a)):
            return True
    return False


def _phonetic_located_match(target: str, heard: str) -> str:
    """When a word-timestamp locator ALREADY confirmed `target` in full sentence context, short isolated clips
    (0.25-0.4s) occasionally suffer 1-onset/offset consonant confusion (e.g. «ношу» -> «прошу», shared «ошу»).
    Return 'cut_head' or 'cut_tail' if `heard` is a single Cyrillic phonetic twin, else ''."""
    tt = _TOKEN_RE.findall(_norm(target))
    hs = _TOKEN_RE.findall(_norm(heard))
    if len(tt) != 1 or len(hs) != 1:
        return ""
    t, h = tt[0], hs[0]
    if len(t) < 4 or len(h) < 4 or abs(len(t) - len(h)) > 1:
        return ""
    if not (_CYR_RE.search(t) and _CYR_RE.search(h)):
        return ""
    tf, hf = t.translate(_RU_VOWEL_FOLD), h.translate(_RU_VOWEL_FOLD)
    if difflib.SequenceMatcher(None, tf, hf).ratio() < 0.65:
        return ""
    need = max(3, min(len(t), len(h)) - 1)
    if tf[-need:] == hf[-need:]:
        return "cut_head"
    if tf[:need] == hf[:need]:
        return "cut_tail"
    return ""


def _phrase_verdict(tt: list[str], heard: str) -> str:
    """heard_verdict for a run of words: the same verdicts, judged on the run's edges. One misheard word inside a
    run of 3+ is the STT, not the clip (fast speech): it still counts as heard."""
    raw = [x for x in re.split(r"[^0-9a-zа-яё-]+", _norm(heard)) if x.strip("-")]
    if not raw:
        return "silent"
    hs = [x.strip("-") for x in raw]
    n = len(tt)
    best_m, best_o = -1, 0
    for o in range(-1, len(hs) - n + 2):
        m = sum(1 for k in range(n) if 0 <= o + k < len(hs) and _close(hs[o + k], tt[k]))
        if m > best_m:
            best_m, best_o = m, o
    m, o = best_m, best_o
    first, last = o, o + n - 1
    if m == n - 1:
        miss_k = next(k for k in range(n) if not (0 <= o + k < len(hs) and _close(hs[o + k], tt[k])))
        if miss_k == n - 1 and (last >= len(hs) or (len(hs[last]) < len(tt[-1]) and tt[-1].startswith(hs[last]))):
            return "cut_tail"
        if miss_k == 0 and (first < 0 or (len(hs[first]) < len(tt[0]) and tt[0].endswith(hs[first]))):
            return "cut_head"
        if not (n >= 3 and 0 < miss_k < n - 1):
            return "miss"
    elif m < n:
        return "miss"
    if raw[first].startswith("-"):
        return "cut_head"
    if raw[last].endswith("-"):
        return "cut_tail"
    # a fuzzy match is not a whole edge word: «сыпается» is 84% like «просыпается» but its «про» is gone (08.12)
    if len(hs[first]) <= len(tt[0]) - 2 and tt[0].endswith(hs[first]):
        return "cut_head"
    if len(hs[last]) <= len(tt[-1]) - 2 and tt[-1].startswith(hs[last]):
        return "cut_tail"
    before, after = first > 0, last < len(hs) - 1
    return "both" if before and after else ("head" if before else ("tail" if after else "exact"))


def heard_verdict(target: str, heard: str) -> str:
    """How a word clip sounds: exact | tail (a piece of the next word after it) | head (of the previous one
    before it) | both | cut_head / cut_tail (the word itself is clipped) | silent | miss. `target` may be a run of
    words (a phrase clip, 08.12): then the run's edges are judged."""
    tt = _TOKEN_RE.findall(_norm(target))
    if len(tt) > 1:
        return _phrase_verdict(tt, heard)
    t = tt[0] if tt else _norm(target)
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
        tok0 = toks[0]
        if t.endswith(tok0) or (len(tok0) >= 4 and len(tok0) < len(t) and _close(tok0, t[-len(tok0):])):
            return "cut_head"
        if t.startswith(tok0) or (len(tok0) >= 4 and len(tok0) < len(t) and _close(tok0, t[:len(tok0)])):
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
        # Bound concurrent yt-dlp + deno JS-challenge solves per loop (4-core ARM64 Kubik thrashes and hits
        # timeout=20s when 10+ resolve_streams run at once, falling into broken 'web' profile).
        lid = id(asyncio.get_running_loop())
        rsem = _resolve_sems.get(lid)
        if rsem is None:
            rsem = _resolve_sems[lid] = asyncio.Semaphore(2)
        async with rsem:
            hit = _streams.get(video_id)
            if hit and hit[0] > time.monotonic():
                return hit[1]
            # (android/ios give only progressive itag 18; plain 'web' fails with 'Requested format is not available')
            for clients in (None, None):
                try:
                    got = await asyncio.wait_for(asyncio.to_thread(_sync, clients), timeout=35.0)
                    _streams[video_id] = (time.monotonic() + STREAM_TTL, got)
                    return got
                except Exception as e:  # noqa: BLE001 - retry once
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


async def live_video_clip(video_id: str, at: float, dur: float, dst: Path) -> bool:
    """Muted live video clip from a character's bubble line so TTS fallback never looks like a frozen still."""
    s = await resolve_streams(video_id)
    v = s["video"]
    d = max(0.5, min(12.0, float(dur or 2.0) + 0.35))
    return await _run([
        "ffmpeg", "-nostdin", "-v", "error", "-y",
        "-headers", _hdr(v), "-ss", f"{max(0.0, at):.3f}", "-t", f"{d:.3f}", "-i", v["url"],
        "-an", "-vf", f"scale=-2:{CLIP_HEIGHT},fps=30,setsar=1",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-pix_fmt", "yuv420p",
        str(dst),
    ], timeout=40)


async def _probe_audio_dur(path: Path) -> float:
    proc = await asyncio.create_subprocess_exec(
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", str(path),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=15)
        return max(0.3, float((out or b"").decode("utf-8", "ignore").strip() or 0.0))
    except Exception:  # noqa: BLE001
        return 2.0


def load_bad_speakers(cache_dir: Path) -> list[dict[str, Any]]:
    """Persisted archive attribution mismatches caught by visual QA (e.g. Mimo mislabeled as Kimi in toster.db)."""
    p = Path(cache_dir) / "archive_words" / "bad_speakers.json"
    with _CACHE_IO_LOCK:
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            return [x for x in raw if isinstance(x, dict)] if isinstance(raw, list) else []
        except (OSError, ValueError):
            return []


def _is_bad_speaker_hit(bad_rows: list[dict[str, Any]], video_id: str, start_sec: float, speaker: str) -> bool:
    if not bad_rows or not video_id or not speaker:
        return False
    sp = _norm(speaker).strip()
    vid = str(video_id).strip()
    st = float(start_sec or 0.0)
    for row in bad_rows:
        if str(row.get("video_id") or "").strip() != vid:
            continue
        if _norm(str(row.get("speaker") or "")).strip() != sp:
            continue
        if abs(float(row.get("start_sec") or 0.0) - st) <= 3.0:
            return True
    return False


def mark_bad_speaker(cache_dir: Path, video_id: str, start_sec: float, speaker: str, reason: str = "") -> dict[str, Any]:
    """Persist a verified wrong-speaker bubble in bad_speakers.json and evict matching cached picks."""
    vid = str(video_id or "").strip()
    sp = str(speaker or "").strip()
    if not vid or not sp:
        return {"ok": False, "error": "video_id и speaker обязательны"}
    st = round(float(start_sec or 0.0), 3)
    d = Path(cache_dir) / "archive_words"
    p = d / "bad_speakers.json"
    picks_p = d / "picks.json"
    with _CACHE_IO_LOCK:
        try:
            d.mkdir(parents=True, exist_ok=True)
            cur = json.loads(p.read_text(encoding="utf-8")) if p.is_file() else []
            if not isinstance(cur, list):
                cur = []
            already = _is_bad_speaker_hit(cur, vid, st, sp)
            if not already:
                cur.append({
                    "video_id": vid, "start_sec": st, "speaker": sp,
                    "reason": str(reason or "")[:200], "ts": round(time.time(), 1),
                })
                cur = cur[-2000:]
                tmp = p.with_suffix(".tmp")
                tmp.write_text(json.dumps(cur, ensure_ascii=False), encoding="utf-8")
                tmp.replace(p)
            # Evict any cached picks.json entries pointing at this mislabeled clip (±3s)
            evicted = 0
            if picks_p.is_file():
                try:
                    pk = json.loads(picks_p.read_text(encoding="utf-8"))
                    if isinstance(pk, dict):
                        keep_pk = {}
                        for k, v in pk.items():
                            parts = str(k).split("|")
                            if len(parts) == 3 and parts[1] == vid:
                                try:
                                    if abs(float(parts[2]) - st) <= 3.0:
                                        evicted += 1
                                        continue
                                except ValueError:
                                    pass
                            keep_pk[k] = v
                        if evicted:
                            tmp_pk = picks_p.with_suffix(".tmp")
                            tmp_pk.write_text(json.dumps(keep_pk, ensure_ascii=False), encoding="utf-8")
                            tmp_pk.replace(picks_p)
                except (OSError, ValueError):
                    pass
            return {"ok": True, "already_known": already, "evicted_picks": evicted, "total_bad": len(cur)}
        except OSError as e:
            return {"ok": False, "error": str(e)}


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
PHRASES = True         # runs of words said together are cut as one clip (08.12)
SPLICE = True          # a missing word built from two of the speaker's words before TTS (08.12)
SPLICE_BUDGET_S = 30.0  # bounded so one unfindable word never burns 60+ s (#4794)
MISS_CACHE_TTL_S = 1800.0  # transient STT misses expire after 30 min; exact hits stay cached permanently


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


def _find_run_idx(words: list[dict[str, Any]], tt: list[str], near: float) -> Optional[tuple[int, int]]:
    """Original indices (first_idx, last_idx) in `words` of the run `tt` nearest to `near`."""
    indexed = [(idx, w, _TOKEN_RE.findall(_norm(str(w.get("word") or "")))[0])
               for idx, w in enumerate(words) if _TOKEN_RE.findall(_norm(str(w.get("word") or "")))]
    n = len(tt)
    starts = []
    for i in range(len(indexed) - n + 1):
        ok = [_close(indexed[i + k][2], tt[k]) for k in range(n)]
        if all(ok) or (n >= 3 and ok[0] and ok[-1] and sum(ok) >= n - 1):
            starts.append(i)
    if not starts:
        return None
    i = min(starts, key=lambda j: abs(float(indexed[j][1]["start"]) - near))
    return indexed[i][0], indexed[i + n - 1][0]


def _find_run(words: list[dict[str, Any]], tt: list[str], near: float) -> Optional[tuple[dict[str, Any], dict[str, Any]]]:
    """First and last STT word of the run `tt` (one misheard word inside a run of 3+ allowed), nearest to `near`."""
    got = _find_run_idx(words, tt, near)
    return (words[got[0]], words[got[1]]) if got is not None else None


async def _locate(word: str, cd: dict[str, Any], locators: Any,
                  sem: asyncio.Semaphore) -> tuple[Optional[tuple[float, float]], float, bytes]:
    """(bounds or None, window start, window WAV without padding)."""
    if callable(locators):
        locators = [(locators, 0.0, 0.0)]
    elif isinstance(locators, tuple):
        locators = [locators]
    a = max(0.0, float(cd["start_sec"]) - LOCATE_BEFORE)
    tt = _TOKEN_RE.findall(_norm(word))
    span = max(0.0, float(cd.get("end_sec") or 0.0) - float(cd["start_sec"]))
    win_len = LOCATE_LEN + (max(0.0, span - 0.5) if len(tt) > 1 else 0.0)     # a phrase needs a longer window
    async with sem:
        try:
            wav = await cut_audio_wav(cd["video_id"], a, a + win_len, pad=False)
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
        if len(tt) > 1:
            run = _find_run(words, tt, near)
            if not run:
                continue
            w0, w1 = run
        else:
            hits = [w for w in words if _close(_norm(str(w.get("word") or "")).strip(".,!?…-—«»\"'"), t)]
            if not hits:
                continue
            w0 = w1 = min(hits, key=lambda x: abs(float(x["start"]) - near))
        w_s, w_e = float(w0["start"]), float(w1["end"])
        if len(tt) > 1:
            # a run's edges are widened to the neighbours, never trimmed in: STT marks the first and last word of a
            # run tight, and «Город засыпае-» / «-сыпается мафия» passed the padded ear check (08.12)
            prev_end = max((float(x["end"]) for x in words if float(x.get("end") or 0) <= w_s + 0.01
                            and x is not w0), default=None)
            nxt = min((float(x["start"]) for x in words if float(x.get("start") or 0) >= w_e - 0.02
                       and x is not w1), default=None)
            s_rel = max(w_s - 0.07, (prev_end + 0.015) if prev_end is not None else 0.0, 0.0)
            e_base = min(w_e + 0.06, (nxt - 0.015) if nxt is not None else w_e + 0.06)
            e_rel = (_tail_extend(wav, max(w_e, e_base), nxt, max_ext=0.10) if TAIL_EXTEND else max(w_e, e_base))
            s0, e0 = a + s_rel, a + e_rel
            if 0.05 <= e0 - s0 <= 0.9 * len(tt) + 1.0:
                return (s0, e0), a, wav
            continue
        # «я», «в»: 2x40 ms ate half the word (08.12): trims scale with the edge word's length.
        # Quiet voiceless fricative/sibilant/plosive onsets («сказки» -> «каски» #4744, «паштет» -> «омлет» #4794):
        # never trim 40 ms into a quiet consonant burst!
        eff_trim_s = (0.01 if trim_s > 0.02 else trim_s) if (t and t[0] in "пктсшщфхцч") else trim_s
        k_s = min(1.0, 0.15 * (float(w0["end"]) - w_s) / max(1e-3, eff_trim_s, trim_e))
        k_e = min(1.0, 0.15 * (w_e - float(w1["start"])) / max(1e-3, trim_s, trim_e))
        later = [float(x["start"]) for x in words if float(x.get("start") or 0) > float(w1["start"]) + 0.02]
        e_rel = (_tail_extend(wav, w_e - trim_e * k_e, min(later) if later else None) if TAIL_EXTEND
                 else w_e - trim_e * k_e)
        s0, e0 = a + w_s + eff_trim_s * k_s, a + e_rel
        if 0.05 <= e0 - s0 <= (2.5 if len(tt) == 1 else 0.9 * len(tt) + 1.0):
            return (s0, e0), a, wav
    return None, a, wav


async def locate_word(word: str, cd: dict[str, Any], locators: "list[Locator] | Locator | Callable[..., Any]",
                      sem: asyncio.Semaphore) -> Optional[tuple[float, float]]:
    """Exact [start, end] of `word` near a caption-timed occurrence, from word timestamps of a 2.4 s window.
    On demand, for only the words a mashup needs: no local model and no laptop (Owner 08.12: the laptop is not
    always on, Kubik must not run models). Locators are tried in order until one hears the word."""
    return (await _locate(word, cd, locators, sem))[0]


def _slice_wav(window: bytes, a: float, st: float, en: float, pad_s: float = 0.3) -> bytes:
    """[st, en] out of a 16 kHz mono window WAV that starts at `a`, padded with 0.3 s of silence; b'' if outside."""
    if not window or st < a - 1e-3:
        return b""
    try:
        with wave.open(io.BytesIO(window), "rb") as w:
            sr = w.getframerate()
            pcm = w.readframes(w.getnframes())
    except Exception:  # noqa: BLE001 - corrupt/truncated WAV bytes
        return b""
    if en > a + len(pcm) / 2 / max(1, sr) + 1e-3:     # the window is 2.4 s for a word, longer for a phrase
        return b""
    i, j = int((st - a) * sr) * 2, int((en - a) * sr) * 2
    seg = pcm[max(0, i):max(0, j)]
    if len(seg) < 400:
        return b""
    pad = b"\x00\x00" * int(sr * pad_s)
    bio = io.BytesIO()
    with wave.open(bio, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(pad + seg + pad)
    return bio.getvalue()


def _lost_letters(word: str, heard: str, verdict: str) -> int:
    tt = _TOKEN_RE.findall(_norm(word))
    hs = _TOKEN_RE.findall(_norm(heard))
    if len(tt) <= 1:
        return max(1, len(_norm(word)) - max((len(x) for x in hs), default=0))
    edge, got = (tt[-1], hs[-1] if hs else "") if verdict == "cut_tail" else (tt[0], hs[0] if hs else "")
    kept = len(got) if got and (edge.startswith(got) if verdict == "cut_tail" else edge.endswith(got)) else 0
    return max(1, len(edge) - kept)


async def _locator_hear(wav: bytes, locate: Any) -> str:
    """Independent second-opinion STT using the word-timestamp locator (e.g. Scribe v2) when primary STT
    mishears an isolated rare/proper noun that the locator already confirmed in sentence context (#4794)."""
    if not wav or locate is None:
        return ""
    locs = [(locate, 0.0, 0.0)] if callable(locate) else ([locate] if isinstance(locate, tuple) else list(locate or ()))
    for fn, _, _ in locs:
        try:
            words = await fn(wav)
            txt = " ".join(str(w.get("word") or "").strip() for w in (words or []) if str(w.get("word") or "").strip())
            if txt:
                return txt
        except Exception:  # noqa: BLE001
            continue
    return ""


async def _hear_candidate(word: str, cd: dict[str, Any], stt: Callable[[bytes], Awaitable[str]],
                          sem: asyncio.Semaphore, locate: Any,
                          located: "Optional[asyncio.Task[tuple[Optional[tuple[float, float]], float, bytes]]]" = None,
                          ) -> dict[str, Any]:
    st, en = float(cd["start_sec"]), float(cd["end_sec"])
    window, a = b"", 0.0
    located_hit = False
    if located is not None or (locate is not None and not cd.get("aligned")):
        bounds, a, window = await (located if located is not None else _locate(word, cd, locate, sem))
        if bounds:
            st, en = bounds
            located_hit = True
    verdict, heard = "miss", ""
    failed = False
    tried: list[tuple[str, str, float, float]] = []
    for attempt in range(2):
        # a run is heard almost bare: 0.3 s of silence let the STT «hear» a clipped first syllable
        # («-сыпается мафия» passed as «просыпается мафия», 08.12)
        is_run = len(_TOKEN_RE.findall(_norm(word))) > 1
        wav = _slice_wav(window, a, st, en, pad_s=0.05 if is_run else 0.3)   # no second YouTube trip if covered
        async with sem:
            try:
                if not wav:
                    wav = (await cut_audio_wav(cd["video_id"], st, en, pad=False) if is_run
                           else await cut_audio_wav(cd["video_id"], st, en))
                heard = (await stt(wav)) if wav else ""
            except Exception as e:  # noqa: BLE001 - stream gone or STT down: try the next occurrence
                log.info("word check %s %s: %s", word, cd["video_id"], e)
                heard = ""
                wav = b""
        if not wav:
            verdict = "miss"
            failed = True        # not heard at all (network, 429): never remembered as a bad occurrence
            break
        verdict = heard_verdict(word, heard)
        if verdict == "miss" and not is_run and (located_hit or cd.get("aligned")):
            ph_v = _phonetic_located_match(word, heard)
            if ph_v:
                verdict = ph_v
        tried.append((verdict, heard, st, en))
        if verdict == "exact" or attempt == 1:
            break
        if verdict in ("tail", "both"):
            en -= 0.07
        if verdict in ("head", "both"):
            st += 0.05
        # a clipped word is widened by about as many letters as were not heard (0.065 s a letter, as guessed)
        lost = _lost_letters(word, heard, verdict)
        if verdict == "cut_tail":
            en += min(0.25, 0.02 + 0.065 * lost)
        if verdict == "cut_head":
            st = max(0.0, st - min(0.2, 0.02 + 0.05 * lost))
        if verdict in ("miss", "silent") or en - st < 0.08:
            break
    if tried:            # a trim that made it worse is undone
        verdict, heard, st, en = min(tried, key=lambda x: _RANK[x[0]])
    return {**cd, "cut": [round(st, 3), round(en, 3)], "heard": heard, "check": verdict,
            **({"_located": True} if (located_hit or cd.get("aligned")) else {}),
            **({"error": True} if failed and not tried else {})}


async def _second_opinion_rescue(word: str, cand: dict[str, Any], sem: asyncio.Semaphore, locate: Any) -> dict[str, Any]:
    """Only when ALL archive candidates missed on primary LLM-STT (e.g. Gemini heard «пожрет» on the only
    «паштет» clip in the archive, #4794), ask the independent word-timestamp locator STT on the exact cut."""
    if locate is None or len(_TOKEN_RE.findall(_norm(word))) != 1 or not cand.get("_located"):
        return cand
    st, en = max(0.0, float(cand["cut"][0]) - 0.02), float(cand["cut"][1]) + 0.02
    async with sem:
        try:
            wav = await cut_audio_wav(cand["video_id"], st, en)
            alt_heard = await _locator_hear(wav, locate) if wav else ""
        except Exception:  # noqa: BLE001
            return cand
    if not alt_heard:
        return cand
    alt_v = heard_verdict(word, alt_heard)
    if alt_v not in ("miss", "silent"):
        return {**cand, "cut": [round(st, 3), round(en, 3)], "heard": alt_heard, "check": alt_v}
    return cand


async def pick_clip(word: str, cands: list[dict[str, Any]], stt: Optional[Callable[[bytes], Awaitable[str]]],
                    sem: asyncio.Semaphore,
                    locate: Any = None,
                    ) -> Optional[dict[str, Any]]:
    """Hear the best occurrence of `word`; only if it is not clean, the next ones together. Best one wins.
    If the first CANDIDATES all miss/fail and more candidates exist, check a second wave up to CANDIDATES_WIDE."""
    pool = cands[:CANDIDATES_WIDE]
    cands = pool[:CANDIDATES]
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
        if first["check"] == "exact":
            return first
        if len(pool) == 1:
            if first["check"] == "miss":
                return await _second_opinion_rescue(word, first, sem, locate)
            return first
        rest = await asyncio.gather(_hear_candidate(word, cands[1], stt, sem, locate, located=spec),
                                    *(_hear_candidate(word, cd, stt, sem, locate) for cd in cands[2:]))
        spec = None
        all_heard = [first, *rest]
        best = min(all_heard, key=lambda g: _RANK[g["check"]])     # stable: earlier (better ranked) wins ties
        if best["check"] in ("miss", "silent") and len(pool) > CANDIDATES:
            extra = await asyncio.gather(*(_hear_candidate(word, cd, stt, sem, locate) for cd in pool[CANDIDATES:]))
            all_heard.extend(extra)
            best = min(all_heard, key=lambda g: _RANK[g["check"]])
        if best["check"] == "miss" and locate is not None:
            for cand in all_heard[:3]:
                rescued = await _second_opinion_rescue(word, cand, sem, locate)
                if rescued["check"] not in ("miss", "silent"):
                    return rescued
        return best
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
        heard = await llm.hear_clip(wav, CHECK_PROMPT)
        if heard.strip():
            return heard
        # the direct Gemini keys answer 429 for the rest of the minute/day (08.12): the ear check then fell to
        # «silent» and kept unchecked clips. A second, independent STT hears the clip instead.
        try:
            return " ".join(str(w.get("word") or "") for w in await llm.word_times(wav))
        except Exception:  # noqa: BLE001
            return ""

    async def tts(text: str, speaker: str) -> bytes:
        # Only use verified TosterScript character voices from TOSTERSCRIPT_FISH_VOICES — NEVER silently
        # substitute a random catalog hit (08.12 #4708: fish.search('Кими') returned a random male voice;
        # 'Зая' returned 'Adam', 'Квен' returned 'Влад а4').
        vid = resolve_fish_character_voice(speaker)
        if not vid:
            return b""
        return await llm.synthesize_voice_ogg(text, provider="fish", voice=vid)

    def _loc(model: str) -> Callable[[bytes], Awaitable[list[dict[str, Any]]]]:
        return lambda w: llm.word_times(w, model=model)

    locate = [(_loc(m), trim, trim) for m, trim in WORD_TIME_LOCATORS]

    async def confirm(wav: bytes) -> str:
        # a second, different STT for spliced words: one model's «yes» is not enough for a made-up join
        return " ".join(str(w.get("word") or "") for w in await llm.word_times(wav))

    return {"stt": stt, "tts": tts, "locate": locate, "confirm": confirm}


PICKS_MAX = 20000


async def _file_wav(src: Path) -> bytes:
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-nostdin", "-v", "error", "-i", str(src), "-vn", "-ac", "1", "-ar", "16000", "-f", "wav", "-",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=60)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        return b""
    return out or b""


async def trim_to_words(src: Path, text: str, dst: Path, *, word_times: Callable[..., Awaitable[list[dict[str, Any]]]],
                        stt: Optional[Callable[[bytes], Awaitable[str]]] = None,
                        pad_head: float = 0.05, pad_tail: float = 0.06) -> dict[str, Any]:
    """Any clip cut to exactly the words `text` by STT word timestamps (OpenRouter), never into a neighbour word,
    quiet endings kept, 12/20 ms fades on the edges, then heard again (08.12: the director cut Зая's words by
    subtitle times and left pieces of the neighbour words in #4695)."""
    tt = _TOKEN_RE.findall(_norm(text))
    wav = await _file_wav(src)
    if not tt or len(wav) < 3200:
        return {"ok": False, "error": "пустой текст или в клипе нет звука"}
    heard_words: list[str] = []
    for model, _trim in WORD_TIME_LOCATORS:
        try:
            words = await word_times(wav, model=model)
        except Exception as e:  # noqa: BLE001
            log.info("trim_to_words %s: %s", model, e)
            continue
        heard_words = [str(w.get("word") or "") for w in words]
        run_idx = _find_run_idx(words, tt, 0.0)
        if run_idx is None:
            continue
        i0, i1 = run_idx
        first, last = words[i0], words[i1]
        prev_end = float(words[i0 - 1]["end"]) if i0 > 0 else None
        nxt = float(words[i1 + 1]["start"]) if i1 + 1 < len(words) else None
        st = float(first["start"]) - pad_head
        if prev_end is not None:
            st = max(st, prev_end + 0.015)
        en = float(last["end"]) + pad_tail
        if nxt is not None:
            en = min(en, nxt - 0.015)
        en = _tail_extend(wav, en, nxt, max_ext=0.10)
        st = max(0.0, st)
        if en - st < 0.08:
            continue
        ok = await _run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-ss", f"{st:.3f}", "-to", f"{en:.3f}", "-i", str(src),
                         "-af", "afade=t=in:d=0.012,areverse,afade=t=in:d=0.02,areverse",
                         "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
                         "-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "160k", "-movflags", "+faststart",
                         str(dst)], timeout=60)
        if not ok or not dst.is_file():
            return {"ok": False, "error": "ffmpeg не смог вырезать"}
        res: dict[str, Any] = {"ok": True, "cut": [round(st, 3), round(en, 3)], "by": model}
        if stt is not None:
            heard = await stt(await _file_wav(dst))
            res.update(heard=heard, check=heard_verdict(text, heard))
        return res
    return {"ok": False, "error": f"в клипе не нашлись слова «{text}»", "heard_words": heard_words[:40]}


USED_MAX = 60


def load_used_clips(cache_dir: Path, chat_id: int) -> list[list[Any]]:
    """[[video_id, start_sec], ...] of this chat's recent mashups (for fresh=True: «другие моменты»)."""
    try:
        d = json.loads((Path(cache_dir) / "archive_words" / f"used_{int(chat_id)}.json").read_text(encoding="utf-8"))
        return [[str(v), float(t)] for v, t in d if v][-USED_MAX:]
    except Exception:  # noqa: BLE001
        return []


def save_used_clips(cache_dir: Path, chat_id: int, clips: list[dict[str, Any]], keep: Optional[list] = None) -> None:
    new_items = [
        [str(c["video_id"]), float(c["cut"][0])]
        for c in clips
        if c.get("kind") == "archive" and c.get("video_id") and c.get("cut")
    ]
    try:
        with _CACHE_IO_LOCK:
            d = Path(cache_dir) / "archive_words"
            d.mkdir(parents=True, exist_ok=True)
            base = [list(x) for x in (keep if keep is not None else load_used_clips(cache_dir, chat_id))]
            used = (base + new_items)[-USED_MAX:]
            tmp = d / f".used_{int(chat_id)}.{uuid.uuid4().hex[:6]}.tmp"
            tmp.write_text(json.dumps(used, ensure_ascii=False), encoding="utf-8")
            tmp.replace(d / f"used_{int(chat_id)}.json")
    except Exception as e:  # noqa: BLE001
        log.info("used clips: %s", e)


def _pick_key(word: str, cd: dict[str, Any]) -> str:
    return f"{' '.join(_TOKEN_RE.findall(_norm(word)))}|{cd['video_id']}|{float(cd['start_sec']):.3f}"


def _load_picks(cache: Path) -> dict[str, dict[str, Any]]:
    """Ear-checked bounds of every occurrence heard so far (08.12: «мафия», «я», «Мистраль» are asked for again
    and again; a remembered exact clip saves ~5-10 s of cut + locate + hearing)."""
    try:
        with _CACHE_IO_LOCK:
            d = json.loads((cache / "picks.json").read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _save_picks(cache: Path, new_picks: dict[str, dict[str, Any]]) -> None:
    if not new_picks:
        return
    with _CACHE_IO_LOCK:
        try:
            cur = json.loads((cache / "picks.json").read_text(encoding="utf-8"))
            merged = cur if isinstance(cur, dict) else {}
        except Exception:  # noqa: BLE001
            merged = {}
        merged.update(new_picks)
        if len(merged) > PICKS_MAX:
            merged = dict(list(merged.items())[-PICKS_MAX:])
        tmp = cache / f".picks.{uuid.uuid4().hex[:6]}.tmp"
        try:
            tmp.write_text(json.dumps(merged, ensure_ascii=False), encoding="utf-8")
            tmp.replace(cache / "picks.json")
        except OSError as e:
            log.info("picks cache: %s", e)
            tmp.unlink(missing_ok=True)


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
    confirm: Optional[Callable[[bytes], Awaitable[str]]] = None,
    avoid: Optional[list[list[Any]]] = None,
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

    # 1. candidates for every word of every speaker (one archive call per line) and runs of words the speaker said
    # in one line (phrase clips: their own intonation and room, Owner 08.12)
    by_line: dict[int, dict[str, Any]] = {}
    runs_by_line: dict[int, list[dict[str, Any]]] = {}
    resolved_forms: dict[str, str] = {}
    for li, ln in enumerate(lines):
        raw_line_txt = str(ln.get("text") or "").strip()
        if not raw_line_txt:
            continue
        spk_l = str(ln.get("speaker") or "")
        by_line[li] = await asyncio.to_thread(arch.words, raw_line_txt, speaker=spk_l, limit=CANDIDATES_WIDE + 2)
        line_toks = [tk for tk in toks if tk["line"] == li]
        r_words = dict((by_line[li] or {}).get("words") or {})
        r_near = dict((by_line[li] or {}).get("near_forms") or {})
        extra_lookup: list[str] = []
        lat_map: dict[int, list[str]] = {}
        line_changed = False
        for tk in line_toks:
            if r_words.get(tk["norm"]):
                continue
            nf_list = [f.get("form") for f in (r_near.get(tk["norm"]) or []) if isinstance(f, dict) and f.get("form")]
            picked_nf = _pick_name_near_form(tk["word"], nf_list)
            if picked_nf:
                resolved_forms[tk["word"]] = picked_nf.capitalize() if tk["word"][:1].isupper() else picked_nf
                tk["norm"] = picked_nf
                tk["word"] = picked_nf.capitalize() if tk["word"][:1].isupper() else picked_nf
                extra_lookup.append(picked_nf)
                line_changed = True
            elif _LATIN_RE.match(tk["norm"]):
                lat_cands = _latin_to_cyrillic_candidates(tk["norm"])
                if lat_cands:
                    lat_map[id(tk)] = lat_cands
                    extra_lookup.extend(lat_cands)
        if extra_lookup:
            extra_res = await asyncio.to_thread(
                arch.words, " ".join(dict.fromkeys(extra_lookup)), speaker=spk_l, limit=CANDIDATES_WIDE + 2
            )
            ex_words = (extra_res or {}).get("words") or {}
            r_words.update(ex_words)
            for tk in line_toks:
                if id(tk) in lat_map:
                    hit_cyr = next((c for c in lat_map[id(tk)] if ex_words.get(c)), "")
                    if hit_cyr:
                        disp = hit_cyr.capitalize() if tk["word"][:1].isupper() else hit_cyr
                        resolved_forms[tk["word"]] = disp
                        tk["orig_word"] = tk["word"]
                        tk["norm"] = hit_cyr
                        tk["word"] = disp
                        line_changed = True
            if isinstance(by_line[li], dict):
                by_line[li]["words"] = r_words
        phrase_text = " ".join(tk["word"] for tk in line_toks) if line_changed else raw_line_txt
        if PHRASES and hasattr(arch, "phrases"):
            try:
                runs_by_line[li] = (await asyncio.to_thread(
                    arch.phrases, phrase_text, speaker=spk_l, limit=CANDIDATES_WIDE)
                ).get("chunks") or []
            except Exception as e:  # noqa: BLE001 - phrases are a bonus: words still cover everything
                log.info("phrases %s: %s", phrase_text, e)
    bad_speakers = load_bad_speakers(cache_dir)
    for tk in toks:
        r = by_line.get(tk["line"]) or {}
        raw_cands = list((r.get("words") or {}).get(tk["norm"]) or [])
        tk["cands"] = [
            c for c in raw_cands
            if not _is_bad_speaker_hit(bad_speakers, str(c.get("video_id") or ""), float(c.get("start_sec") or 0.0), tk["speaker"])
        ]
        tk["near"] = [f.get("form") for f in ((r.get("near_forms") or {}).get(tk["norm"]) or [])]
    if bad_speakers:
        for li, chunks in runs_by_line.items():
            spk_li = str(lines[li].get("speaker") or "")
            for ch in chunks:
                ch["cands"] = [
                    c for c in (ch.get("cands") or [])
                    if not _is_bad_speaker_hit(bad_speakers, str(c.get("video_id") or ""), float(c.get("start_sec") or 0.0), spk_li)
                ]

    # fewer distinct videos = fewer 6 s stream lookups: among near-equal occurrences prefer a video other words of
    # the phrase also come from
    vid_words: dict[str, set[int]] = {}
    for i, tk in enumerate(toks):
        for c in tk["cands"]:
            vid_words.setdefault(c["video_id"], set()).add(i)
    for i, tk in enumerate(toks):
        tk["cands"].sort(key=lambda c: -(float(c.get("quality") or 0.0)
                                         + 0.35 * min(3, len(vid_words.get(c["video_id"], set()) - {i}))))

    if avoid:
        # «возьми другие моменты» (Owner 08.12): the previous mashup's occurrences go last, never vanish — a word
        # said once in the whole archive keeps its only clip
        bad = {(str(v), int(round(float(t)))) for v, t in avoid if v}

        def _used(c: dict[str, Any]) -> bool:
            t = float(c.get("start_sec") or 0.0)
            return any((c.get("video_id"), int(round(t)) + d) in bad for d in (-1, 0, 1))
        for tk in toks:
            tk["cands"].sort(key=_used)
        for chunks in runs_by_line.values():
            for ch in chunks:
                ch["cands"] = sorted(ch.get("cands") or [], key=_used)

    picks = _load_picks(cache)
    new_picks: dict[str, dict[str, Any]] = {}
    # units: a run of words said together is one clip; every other word is its own clip
    line_first: dict[int, int] = {}
    for i, tk in enumerate(toks):
        line_first.setdefault(tk["line"], i)
    units: list[dict[str, Any]] = []
    in_run: set[int] = set()
    for li, chunks in runs_by_line.items():
        for ch in chunks:
            ids = [line_first[li] + ch["start"] + k for k in range(ch["len"])]
            if not ch.get("cands") or any(i >= len(toks) or toks[i]["line"] != li for i in ids):
                continue
            units.append({"ids": ids, "word": " ".join(toks[i]["word"] for i in ids), "cands": ch["cands"]})
            in_run.update(ids)
    units += [{"ids": [i], "word": tk["word"], "cands": tk["cands"]} for i, tk in enumerate(toks) if i not in in_run]
    units.sort(key=lambda u: u["ids"][0])
    _phase("archive")
    # warm the stream URLs of the first choices only; later candidates resolve on demand
    vids = list(dict.fromkeys(u["cands"][0]["video_id"] for u in units if u["cands"]))

    async def _warm(v: str) -> None:
        async with res_sem:
            try:
                await resolve_streams(v)
            except Exception as e:  # noqa: BLE001
                log.info("resolve %s: %s", v, e)
    # no barrier: the word checks start at once and wait only for their own video's lookup (shared, locked)
    warm = [asyncio.create_task(_warm(v)) for v in vids]

    # 2-4 as a pipeline: each clip is cut as soon as it is chosen; the missing words are voiced while the cuts run
    # (08.12: hear -> cut -> TTS one after another cost ~30-60 s of waiting)
    def _is_fresh_cached_miss(word_s: str, k: Optional[dict[str, Any]], now_ts: float) -> bool:
        if not k or k.get("check") != "miss":
            return False
        if _phonetic_located_match(word_s, str(k.get("heard") or "")):
            return False
        ts_val = float(k.get("ts") or 0.0)
        # Legacy entries without `ts` or older than MISS_CACHE_TTL_S expire so rare words never stay poisoned (#4794)
        return ts_val > 0.0 and (now_ts - ts_val) < MISS_CACHE_TTL_S

    async def _choose(u: dict[str, Any]) -> None:
        orig_cand_count = len(u["cands"])
        if stt is not None and u["cands"]:
            # heard before (any mashup since): an exact clip is reused at once, a fresh miss is deprioritized
            known = [(cd, picks.get(_pick_key(u["word"], cd))) for cd in u["cands"]]
            hit = next(((cd, k) for cd, k in known[:CANDIDATES] if k and k.get("check") == "exact"
                        and not (avoid and _used(cd))), None)
            if hit:
                u["pick"] = {**hit[0], **hit[1], "cached": True}
                return
            now_ts = time.time()
            fresh_cands = [cd for cd, k in known if not _is_fresh_cached_miss(u["word"], k, now_ts)]
            # Never starve a rare word whose only 1-2 archive occurrences had a transient STT miss (#4794 «Паштет»)
            u["cands"] = fresh_cands if fresh_cands else [cd for cd, _ in known[:2]]
        u["pick"] = await pick_clip(u["word"], u["cands"], stt, hear_sem, locate) if u["cands"] else None
        p = u["pick"]
        if p and stt is not None and p.get("check") != "unchecked" and not p.get("error"):
            # Do not permanently poison picks.json on ASCII hallucinations or rare 1-2 occurrence words (#4708, #4794)
            heard_s = str(p.get("heard") or "").strip()
            ascii_hallucination = (
                p["check"] == "miss"
                and bool(_CYR_RE.search(u["word"]))
                and bool(heard_s)
                and not _CYR_RE.search(heard_s)
            )
            skip_rare_miss = p["check"] == "miss" and orig_cand_count <= 2
            if not ascii_hallucination and not skip_rare_miss:
                entry: dict[str, Any] = {"cut": p["cut"], "heard": heard_s, "check": p["check"]}
                if p["check"] == "miss":
                    entry["ts"] = round(time.time(), 1)
                picks[_pick_key(u["word"], p)] = entry
                new_picks[_pick_key(u["word"], p)] = entry
        # «miss» on every occurrence: the character's voice via TTS. An empty hearing («silent») is far more often the
        # STT giving up on a 0.3 s clip than a silent aligned cut: keep the archive clip then. A phrase is held to
        # more: a clipped or silent run falls back to its single words.
        if p and (p["check"] == "miss" or (len(u["ids"]) > 1 and p["check"] in ("silent", "cut_head", "cut_tail"))):
            u["pick"] = None

    async def _cut(u: dict[str, Any]) -> None:
        p = u.get("pick")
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
                for i in u["ids"]:
                    toks[i]["pick"] = None
                    toks[i]["cut_failed"] = True
                    toks[i].pop("merged_into", None)
                return
        try:
            cp.touch()
        except OSError:
            pass
        toks[u["ids"][0]]["file"] = write(f"aw_{u['ids'][0]:02d}_{uuid.uuid4().hex[:4]}.mp4", cp.read_bytes())

    def _claim(u: dict[str, Any]) -> None:
        i0 = u["ids"][0]
        toks[i0]["pick"] = u["pick"]
        if len(u["ids"]) > 1:
            toks[i0]["run_word"] = u["word"]
        for i in u["ids"][1:]:
            toks[i]["pick"] = u["pick"]
            toks[i]["merged_into"] = i0

    cuts: list["asyncio.Task[None]"] = []

    async def _resolve(u: dict[str, Any]) -> None:
        await _choose(u)
        if u["pick"] is None and len(u["ids"]) > 1:
            subs = [{"ids": [i], "word": toks[i]["word"], "cands": toks[i]["cands"]} for i in u["ids"]]
            await asyncio.gather(*(_choose(x) for x in subs))
            for x in subs:
                if x["pick"]:
                    _claim(x)
                    cuts.append(asyncio.create_task(_cut(x)))
            return
        if u["pick"]:
            _claim(u)
            cuts.append(asyncio.create_task(_cut(u)))

    await asyncio.gather(*(_resolve(u) for u in units))
    await asyncio.gather(*warm)
    _phase("streams_hear")

    tts_used: list[str] = []
    tts_no_voice_speakers: set[str] = set()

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
        phrase = " ".join(toks[i].get("orig_word") or toks[i]["word"] for i in run)
        if not (tts_fill and tts):       # no deadline here: a voiced word beats a hole (always a result, 07.12)
            return
        try:
            audio = await tts(phrase, tk0["speaker"])
        except Exception as e:  # noqa: BLE001
            log.info("tts %s: %s", phrase, e)
            audio = b""
        if not audio:
            from .fish_voice import resolve_fish_character_voice
            if tk0["speaker"] and not resolve_fish_character_voice(tk0["speaker"]):
                tts_no_voice_speakers.add(tk0["speaker"])
            return
        # Prefer a muted live video clip of the same speaker over a frozen still frame (Owner 08.12)
        same = [toks[j] for j in range(len(toks)) if toks[j].get("pick") and toks[j]["speaker"] == tk0["speaker"]]
        frame_src = same[0]["pick"] if same else None
        with tempfile.TemporaryDirectory(prefix="awt_") as td:
            tdp = Path(td)
            aud = tdp / "t.bin"
            aud.write_bytes(audio)
            aud_dur = await _probe_audio_dur(aud)
            bg_vid = tdp / "bg.mp4"
            img = tdp / "f.jpg"
            got_live = False
            got_still = False
            spot = await asyncio.to_thread(_speaker_spot, arch, tk0["speaker"])
            live_candidates: list[tuple[str, float]] = []
            if spot:
                live_candidates.append(spot)
            if frame_src:
                live_candidates.append((str(frame_src["video_id"]), max(0.0, float(frame_src["cut"][0]))))
            for lv_vid, lv_at in live_candidates:
                try:
                    if await live_video_clip(lv_vid, lv_at, aud_dur, bg_vid) and bg_vid.is_file() and bg_vid.stat().st_size > 2000:
                        got_live = True
                        break
                except Exception:  # noqa: BLE001
                    continue
            if not got_live:
                for lv_vid, lv_at in live_candidates:
                    try:
                        if await still_frame(lv_vid, lv_at + 0.05, img) and img.is_file():
                            got_still = True
                            break
                    except Exception:  # noqa: BLE001
                        continue
            out = tdp / "o.mp4"
            if got_live:
                vin = ["-stream_loop", "-1", "-i", str(bg_vid)]
                v_flt = f"scale=-2:{CLIP_HEIGHT},fps=30,setsar=1,format=yuv420p"
            elif got_still:
                # Subtle gentle zoom-in fallback with fixed crop dimensions so even a still feels alive
                vin = ["-loop", "1", "-i", str(img)]
                v_flt = f"scale=-2:{CLIP_HEIGHT},fps=30,setsar=1,format=yuv420p"
                try:
                    from PIL import Image as _PilImg
                    with _PilImg.open(img) as _im:
                        _iw, _ih = _im.size
                    if _iw > 0 and _ih > 0:
                        _tw = max(2, int(round(_iw * CLIP_HEIGHT / _ih)) // 2 * 2)
                        _th = CLIP_HEIGHT
                        v_flt = (
                            f"scale={_tw}:{_th},fps=30,"
                            f"scale=w=trunc({_tw}*(1+0.03*min(1\\,t/3))/2)*2:"
                            f"h=trunc({_th}*(1+0.03*min(1\\,t/3))/2)*2:eval=frame,"
                            f"crop={_tw}:{_th},setsar=1,format=yuv420p"
                        )
                except Exception:  # noqa: BLE001
                    pass
            else:
                vin = ["-f", "lavfi", "-i", f"color=c=black:s=854x{CLIP_HEIGHT}"]
                v_flt = f"scale=-2:{CLIP_HEIGHT},fps=30,setsar=1,format=yuv420p"
            ok = await _run(["ffmpeg", "-nostdin", "-v", "error", "-y", *vin, "-i", str(aud),
                             "-map", "0:v:0", "-map", "1:a:0",
                             "-af", "silenceremove=start_periods=1:start_threshold=-45dB:stop_periods=-1:"
                                    "stop_threshold=-45dB:stop_duration=0.15,afade=t=in:d=0.01",
                             "-vf", v_flt, "-shortest",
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

    # a word the character never said: first built from two words they did say (their real voice), then TTS
    spliced: list[str] = []

    async def _splice(i: int) -> None:
        from .tool_domains.archive_find import speaker_counts
        from .word_splice import splice_word
        tk = toks[i]
        try:
            own = await asyncio.to_thread(speaker_counts, arch, tk["speaker"])
            got = await asyncio.wait_for(
                splice_word(arch, tk["word"], tk["speaker"], own,
                            pick=lambda w, c: pick_clip(w, c, stt, hear_sem, locate),
                            stt=stt, confirm=confirm, cache=cache, sem=hear_sem),  # type: ignore[arg-type]
                timeout=max(5.0, min(SPLICE_BUDGET_S, deadline_s - (time.monotonic() - t0) - 45.0)))
        except (Exception, asyncio.TimeoutError) as e:  # noqa: BLE001 - a splice is a bonus: TTS still covers the word
            log.info("splice %s: %s", tk["word"], e)
            got = None
        if got:
            hp = got["head"]
            src_words = [hp["word"]] if not got["tail"].get("from") else [hp["word"], got["tail"]["word"]]
            tk["pick"] = {**hp, "check": "exact", "heard": got["heard"], "spliced": True,
                          "spliced_from": src_words}
            tk["file"] = write(f"aw_{i:02d}_spl_{uuid.uuid4().hex[:4]}.mp4", Path(got["path"]).read_bytes())
            spliced.append(tk["word"])

    if SPLICE and stt is not None and locate is not None:
        await asyncio.gather(*(_splice(i) for i, tk in enumerate(toks)
                               if not tk.get("pick") and tk.get("merged_into") is None and len(tk["norm"]) >= 3))
    # words with no usable occurrence are known now: voice them while the chosen ones are being cut
    await asyncio.gather(*(_voice(r) for r in _runs(lambda tk: not tk.get("pick"))), *list(cuts))
    # a cut that failed after the pick leaves a hole: voice those too
    late = _runs(lambda tk: tk.get("cut_failed") and not tk.get("file") and tk.get("merged_into") is None)
    if late:
        await asyncio.gather(*(_voice(r) for r in late))
    tts_used.sort(key=lambda ph: next((i for i, tk in enumerate(toks) if tk.get("tts_phrase") == ph), 0))
    _phase("video_tts")
    await asyncio.to_thread(_trim_cache, cache)
    await asyncio.to_thread(_save_picks, cache, new_picks)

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
            "src": tk["file"], "word": tk.get("run_word") or tk["word"], "line": tk["line_text"],
            "speaker": tk["speaker"], "kind": "archive", "words_in_clip": len(tk.get("run_word", "x").split()),
            "video_id": p["video_id"], "video": p.get("video", ""), "at": p.get("at", ""), "link": p.get("link", ""),
            "heard": p.get("heard", ""), "check": p.get("check", ""), "cut": p.get("cut"),
            **({"spliced_from": p["spliced_from"]} if p.get("spliced") else {}),
            "source_label": f"{str(p.get('video') or '')[:26]} · {p.get('at', '')}",
        })
    checks: dict[str, int] = {}
    for c in clips:
        if c["kind"] == "archive":
            checks[c["check"]] = checks.get(c["check"], 0) + 1
    near_missing = {tk["word"]: tk["near"] for tk in toks if not tk.get("file") and tk.get("merged_into") is None and tk.get("near")}
    next_hint = ("собери: build_sentence_mashup(clips=res['clips'], dst=...) — word/line/source_label уже есть; "
                 "для песни: build_song_mashup(clips=res['clips'], song_path=..., lyrics=...)")
    if tts_no_voice_speakers and missing:
        spks = ", ".join(sorted(tts_no_voice_speakers))
        next_hint = (f"у {spks} нет верифицированного голоса на Fish Audio (чужим голосом не подменяли!): "
                     f"не нашлись слова {missing} — перефразируй эти слова реальными словами персонажа из архива "
                     f"(toster_archive action=words / near_forms) и вызови fetch_archive_words ещё раз.")
    return {
        "ok": bool(clips),
        "clips": clips,
        "words_total": len(toks),
        "from_archive": sum(int(c.get("words_in_clip") or 1) for c in clips if c["kind"] == "archive"),
        "phrase_clips": [c["word"] for c in clips if int(c.get("words_in_clip") or 1) > 1],
        "spliced_words": spliced,
        "voiced_by_tts": tts_used,
        "not_made": missing,
        **({"resolved_forms": resolved_forms} if resolved_forms else {}),
        **({"near_forms": near_missing} if near_missing else {}),
        **({"tts_skipped_no_voice": sorted(tts_no_voice_speakers)} if tts_no_voice_speakers else {}),
        "ear_check": checks,
        "elapsed_sec": round(time.monotonic() - t0, 1),
        "phases_sec": phases,
        "next": next_hint,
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
