"""A word a character never said, built from two words they did say (v11.9, Owner 08.12).

«мужчина» by Зая: the archive has only «мужчины». Keep «мужчин» of «мужчины» up to the middle of its «н» and add
«на» of her «она» from the middle of ITS «н»: a join inside a sustained sound (vowel, н, м, л, р, с…) is what
concatenative speech has always done, and it is not heard. The cut points are searched on a small grid around the
letter-proportional guess and every variant is heard by the STT; a variant counts only when the STT hears exactly
the target word, and a second, different STT confirms it. Prototype 08.12: «мужчина» heard exactly at 8 of 9 cut
points, «завоевал» (Гемма: «завоевать» + «узнал») at the centre.

Real voice beats a TTS voice: this runs before the TTS fallback, only for words of 4+ letters.
"""

from __future__ import annotations

import asyncio
import io
import logging
import os
import uuid
import wave
from collections import Counter
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

import numpy as np

log = logging.getLogger("slavik.word_splice")

# a join inside these is not heard; inside a stop (п, т, к, б, д, г) or ц/ч it clicks
CONTINUANT = set("аеиоуыэюяйлмнрсшщжзфвх")
GRID = (-0.04, 0.0, 0.04)
MIN_LEN = 3
HEADS = 2
TAILS = 3
TRIM_GRID = (0.0, -0.04, 0.04, -0.08)


def _norm(s: str) -> str:
    return (s or "").lower().replace("ё", "е")


def trim_plans(target: str, own: Counter) -> list[str]:
    """Speaker words that are `target` + 1-2 trailing inflected letters (e.g. «паштета» -> «паштет»).
    A single-take tail trim beats a 2-word splice in both speed and audio naturalness (#4794)."""
    t = _norm(target)
    if len(t) < 4:
        return []
    cands = [
        (len(w) - len(t), -int(own[w]), w)
        for w in own
        if w != t and w.startswith(t) and 1 <= len(w) - len(t) <= 2
    ]
    cands.sort()
    return [w for _, _, w in cands[:3]]


def plans(target: str, own: Counter) -> list[tuple[str, int, str, list[str]]]:
    """(head word, letters kept from it, suffix incl. the join letter, tail donor words), best first."""
    t = _norm(target)
    n = len(t)
    if n < MIN_LEN:
        return []
    min_p = max(2, -(-n * 55 // 100))
    heads = []
    for w in own:
        cp = len(os.path.commonprefix([w, t]))
        if cp >= min_p and w != t:
            heads.append((cp, own[w], w))
    heads.sort(key=lambda x: (-x[0], -x[1]))
    out: list[tuple[str, int, str, list[str]]] = []
    for cp, _cnt, head in heads[:HEADS * 3]:
        for p in range(min(cp, n - 1), min_p - 1, -1):
            if t[p - 1] not in CONTINUANT:
                continue
            suffix = t[p - 1:]
            tails = sorted((w for w in own if w.endswith(suffix) and w != head and w != t),
                           key=lambda w: (len(w) - len(suffix) > 6, -own[w], len(w)))
            if tails:
                out.append((head, p, suffix, tails[:TAILS]))
                break
        if len(out) >= HEADS:
            break
    return out


def _pcm(w: bytes) -> np.ndarray:
    with wave.open(io.BytesIO(w), "rb") as f:
        return np.frombuffer(f.readframes(f.getnframes()), dtype="<i2").astype(np.float32)


def _wav(x: np.ndarray, pad: float = 0.05) -> bytes:
    z = np.zeros(int(16000 * pad), dtype=np.float32)
    b = io.BytesIO()
    with wave.open(b, "wb") as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(16000)
        f.writeframes(np.clip(np.concatenate([z, x, z]), -32768, 32767).astype("<i2").tobytes())
    return b.getvalue()


def _rms_active(x: np.ndarray) -> float:
    if x.size == 0:
        return 0.0
    peak = float(np.max(np.abs(x)))
    if peak < 1e-6:
        return 0.0
    act = x[np.abs(x) >= peak * 0.08]
    arr = act if act.size >= 32 else x
    return float(np.sqrt(np.mean(arr.astype(np.float64) ** 2)))


def _f0_median_16k(x: np.ndarray, sr: int = 16000) -> float:
    """Fast YIN median pitch (Hz) on 16 kHz mono PCM for prosody-matched word splicing; 0 if unvoiced."""
    w, hop = int(0.035 * sr), int(0.01 * sr)
    tmin, tmax = int(sr / 650), int(sr / 75)
    if x.size < w + tmax + 1:
        return 0.0
    xf = x.astype(np.float64) / 32768.0
    f0s: list[float] = []
    for i in range(0, len(xf) - w - tmax, hop):
        fr = xf[i: i + w + tmax]
        if float(np.sqrt(np.mean(fr[:w] ** 2))) < 0.012:
            continue
        d = np.array([np.sum((fr[:w] - fr[t: t + w]) ** 2) for t in range(1, tmax)])
        cmnd = d * np.arange(1, tmax) / (np.cumsum(d) + 1e-12)
        cand = np.flatnonzero(cmnd[tmin:] < 0.16)
        if cand.size:
            f0s.append(sr / float(tmin + cand[0] + 1))
    return float(np.median(f0s)) if len(f0s) >= 2 else 0.0


def _match_gain_pitch(head_seg: np.ndarray, tail_seg: np.ndarray) -> tuple[float, float]:
    """Return safe (tail_gain, tail_pitch_ratio) to blend tail seamlessly into head."""
    ra, rb = _rms_active(head_seg), _rms_active(tail_seg)
    gain = float(np.clip(ra / rb, 0.55, 1.80)) if (ra > 1e-3 and rb > 1e-3) else 1.0
    fa, fb = _f0_median_16k(head_seg), _f0_median_16k(tail_seg)
    pitch = 1.0
    if fa > 0.0 and fb > 0.0:
        ratio = fa / fb
        # Only nudge genuine moderate pitch gaps (within ±3.5 semitones) so timbre stays natural
        if 0.65 <= ratio <= 1.55:
            pitch = float(np.clip(ratio, 0.82, 1.22))
    return round(gain, 3), round(pitch, 4)


def _join(a: np.ndarray, b: np.ndarray, n: int = 128) -> np.ndarray:
    gain, _ = _match_gain_pitch(a, b)
    b_bal = np.clip(b * gain, -32768.0, 32767.0).astype(np.float32) if abs(gain - 1.0) > 0.05 else b
    n = min(n, len(a), len(b_bal))
    if n <= 0:
        return np.concatenate([a, b_bal])
    r = np.linspace(1.0, 0.0, n, dtype=np.float32)
    return np.concatenate([a[:-n], a[-n:] * r + b_bal[:n] * (1.0 - r), b_bal[n:]])


async def splice_word(
    arch: Any,
    word: str,
    speaker: str,
    own: Counter,
    *,
    pick: Callable[[str, list[dict[str, Any]]], Awaitable[Optional[dict[str, Any]]]],
    stt: Callable[[bytes], Awaitable[str]],
    confirm: Optional[Callable[[bytes], Awaitable[str]]],
    cache: Path,
    sem: Optional[asyncio.Semaphore] = None,
) -> Optional[dict[str, Any]]:
    """An mp4 of `word` in `speaker`'s voice spliced from two of their words, or None."""
    from . import archive_clips as ac

    t = _norm(word)
    trial_sem = sem or asyncio.Semaphore(4)

    async def _audio(w: str) -> Optional[tuple[dict[str, Any], np.ndarray]]:
        # pick + cut of one donor word; all donors of a word are fetched at once (one by one it was 13 s each)
        occ = (await asyncio.to_thread(arch.words, w, speaker=speaker, limit=3)).get("words", {}).get(w) or []
        pk = await pick(w, occ) if occ else None
        if not pk or pk["check"] not in ("exact", "tail", "head"):
            return None
        st, en = pk["cut"]
        raw_w = await ac.cut_audio_wav(pk["video_id"], st, en, pad=False)
        if not raw_w or len(raw_w) < 200:
            return None
        return pk, _pcm(raw_w)

    # 0. Fast single-take tail-trim when the speaker already said an inflected superstring (e.g. «паштета» -> «паштет»)
    for donor_w in trim_plans(t, own):
        got_d = await _audio(donor_w)
        if not got_d:
            continue
        hp, h_audio = got_d
        hd = len(h_audio) / 16000
        if hd < 0.16:
            continue
        base_cut = (len(t) / len(donor_w)) * hd

        async def _trim_trial(dt: float) -> Optional[tuple[float, str, str]]:
            clen = base_cut + dt
            if not (0.12 <= clen <= hd - 0.03):
                return None
            seg = h_audio[: int(clen * 16000)].copy()
            fade_n = min(192, len(seg))
            if fade_n > 0:
                seg[-fade_n:] *= np.linspace(1.0, 0.0, fade_n, dtype=np.float32)
            async with trial_sem:
                heard = await stt(_wav(seg, 0.12))
            return clen, heard, ac.heard_verdict(t, heard)

        tr_raw = await asyncio.gather(*(_trim_trial(dt) for dt in TRIM_GRID), return_exceptions=True)
        tr_ok = [r for r in tr_raw if isinstance(r, tuple) and r[2] == "exact"]
        log.info("trim %s/%s: %s %d/%d exact", speaker, t, donor_w, len(tr_ok), len(TRIM_GRID))
        for clen, _heard, _v in tr_ok[:2]:
            seg = h_audio[: int(clen * 16000)].copy()
            fade_n = min(192, len(seg))
            if fade_n > 0:
                seg[-fade_n:] *= np.linspace(1.0, 0.0, fade_n, dtype=np.float32)
            if confirm is not None:
                try:
                    async with trial_sem:
                        second = await confirm(_wav(seg, 0.25))
                except Exception:  # noqa: BLE001
                    second = ""
                if second and ac.heard_verdict(t, second) != "exact":
                    continue
                if not second and len(tr_ok) < 2:
                    continue
            elif len(tr_ok) < 2:
                continue
            out = await _render_trim(hp, clen, cache)
            if not out:
                break
            w16 = await _wav16(out)
            if not w16 or len(w16) < 200:
                continue
            async with trial_sem:
                final = await stt(_wav(_pcm(w16), 0.10))
            if ac.heard_verdict(t, final) != "exact":
                log.info("trim %s: final clip heard as %r", t, final)
                continue
            return {"path": out, "heard": final, "head": {**hp, "word": donor_w, "keep": t},
                    "tail": {**hp, "word": donor_w, "from": ""}}

    for head, p, suffix, tails in plans(t, own):
        got = await asyncio.gather(_audio(head), *(_audio(w) for w in tails), return_exceptions=True)
        if not got[0] or isinstance(got[0], BaseException):
            continue
        hp, h_audio = got[0]
        for tail, tg in zip(tails, got[1:]):
            if not tg or isinstance(tg, BaseException):
                continue
            tp, t_audio = tg
            hd, td = len(h_audio) / 16000, len(t_audio) / 16000
            if hd < 0.1 or td < 0.06:
                continue
            h_pos = (p - 0.5) / len(head) * hd                     # middle of the join letter in the head word
            t_pos = (len(tail) - len(suffix) + 0.5) / len(tail) * td

            async def trial(dh: float, dt: float) -> Optional[tuple[float, float, str, str]]:
                ch, ct = h_pos + dh, t_pos + dt
                if not (0.05 < ch < hd - 0.01 and 0.0 < ct < td - 0.03):
                    return None
                async with trial_sem:
                    heard = await stt(_wav(_join(h_audio[: int(ch * 16000)], t_audio[int(ct * 16000):])))
                return ch, ct, heard, ac.heard_verdict(t, heard)

            grid = sorted(((dh, dt) for dh in GRID for dt in GRID), key=lambda g: abs(g[0]) + abs(g[1]))
            raw_res = await asyncio.gather(*(trial(*g) for g in grid), return_exceptions=True)
            res = [r for r in raw_res if isinstance(r, tuple)]
            exact = [r for r in res if r[3] == "exact"]
            log.info("splice %s/%s: %s+%s %d/%d exact", speaker, t, head, tail, len(exact), len(res))
            for ch, ct, _heard, _v in exact[:3]:
                if confirm is not None:
                    try:
                        async with trial_sem:
                            second = await confirm(_wav(_join(h_audio[: int(ch * 16000)], t_audio[int(ct * 16000):]), 0.3))
                    except Exception:  # noqa: BLE001
                        second = ""
                    if second and ac.heard_verdict(t, second) != "exact":
                        continue
                    if not second and len(exact) < 3:
                        continue
                elif len(exact) < 3:
                    continue
                t_gain, t_pitch = _match_gain_pitch(h_audio[: int(ch * 16000)], t_audio[int(ct * 16000):])
                out = await _render(hp, tp, ch, ct, td, cache, tail_gain=t_gain, tail_pitch=t_pitch)
                if not out:
                    break
                w16 = await _wav16(out)
                if not w16 or len(w16) < 200:
                    continue
                async with trial_sem:
                    final = await stt(_wav(_pcm(w16), 0.05))
                if ac.heard_verdict(t, final) != "exact":
                    log.info("splice %s: final clip heard as %r", t, final)
                    continue
                return {"path": out, "heard": final, "head": {**hp, "word": head, "keep": t[:p]},
                        "tail": {**tp, "word": tail, "from": suffix}}
    return None


async def _wav16(mp4: Path) -> bytes:
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-nostdin", "-v", "error", "-i", str(mp4), "-vn", "-ac", "1", "-ar", "16000", "-f", "wav", "-",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=30)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        return b""
    return out or b""


async def _render_trim(hp: dict[str, Any], cut_len: float, cache: Path) -> Optional[Path]:
    """Clean single-source trim of an inflected superstring word (zero splice seam)."""
    from . import archive_clips as ac

    hst = max(0.0, float(hp["cut"][0]))
    dur = max(0.10, float(cut_len))
    src_clip = cache / f"splh_{hp['video_id']}_{int(hst * 1000)}_{int(dur * 1000)}.mp4"
    if not (src_clip.is_file() and src_clip.stat().st_size > 1000):
        src_clip.unlink(missing_ok=True)
        if not await ac.cut_video(hp["video_id"], hst, hst + dur + 0.04, src_clip):
            return None
    out = cache / f"spl_{uuid.uuid4().hex[:10]}.mp4"
    fade_st = max(0.0, dur - 0.015)
    ok = await ac._run([
        "ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(src_clip),
        "-vf", f"trim=0:{dur:.3f},setpts=PTS-STARTPTS",
        "-af", f"atrim=0:{dur:.3f},asetpts=PTS-STARTPTS,afade=t=out:st={fade_st:.3f}:d=0.015",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "160k", "-movflags", "+faststart",
        str(out),
    ], timeout=45)
    return out if ok and out.is_file() and out.stat().st_size > 1000 else None


async def _render(hp: dict[str, Any], tp: dict[str, Any], ch: float, ct: float, td: float,
                  cache: Path, *, tail_gain: float = 1.0, tail_pitch: float = 1.0) -> Optional[Path]:
    """Head video runs on under the whole word; the audio switches to the tail donor at the join (8 ms crossfade),
    with RMS loudness and gentle formant-preserving pitch matching so the splice sounds cohesive."""
    from . import archive_clips as ac

    hst = max(0.0, float(hp["cut"][0]))
    tst = max(0.0, float(tp["cut"][0]))
    tail_len = max(0.03, td - ct)
    dur = ch + tail_len
    pre = 0.02
    t_cut_start = max(0.0, tst + ct - pre)
    actual_pre = max(0.0, (tst + ct) - t_cut_start)
    with_h = cache / f"splh_{hp['video_id']}_{int(hst * 1000)}_{int(dur * 1000)}.mp4"
    with_t = cache / f"splt_{tp['video_id']}_{int(t_cut_start * 1000)}_{int(tail_len * 1000)}.mp4"

    async def _cut(vid: str, a: float, b: float, dst: Path) -> bool:
        if dst.is_file() and dst.stat().st_size > 1000:
            return True
        dst.unlink(missing_ok=True)
        return await ac.cut_video(vid, a, b, dst)

    oks = await asyncio.gather(_cut(hp["video_id"], hst, hst + dur + 0.05, with_h),
                               _cut(tp["video_id"], t_cut_start, tst + ct + tail_len, with_t))
    if not all(oks):
        return None
    out = cache / f"spl_{uuid.uuid4().hex[:10]}.mp4"
    t_flt_extra: list[str] = []
    if abs(tail_gain - 1.0) > 0.05:
        t_flt_extra.append(f"volume={max(0.55, min(1.80, float(tail_gain))):.3f}")
    if abs(tail_pitch - 1.0) > 0.025:
        t_flt_extra.append(f"rubberband=pitch={max(0.82, min(1.22, float(tail_pitch))):.4f}:transients=crisp:formant=preserved")

    def _build_fc(use_pitch: bool) -> str:
        t_extra = [f for f in t_flt_extra if use_pitch or not f.startswith("rubberband")]
        t_chain = ("," + ",".join(t_extra)) if t_extra else ""
        return (f"[0:a]atrim=0:{ch + 0.004:.3f},asetpts=PTS-STARTPTS[a0];"
                f"[1:a]atrim=start={max(0.0, actual_pre - 0.004):.3f},asetpts=PTS-STARTPTS{t_chain}[a1];"
                "[a0][a1]acrossfade=d=0.008:c1=tri:c2=tri[a];"
                f"[0:v]trim=0:{dur:.3f},setpts=PTS-STARTPTS[v]")

    ok = await ac._run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(with_h), "-i", str(with_t),
                        "-filter_complex", _build_fc(True), "-map", "[v]", "-map", "[a]",
                        "-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-pix_fmt", "yuv420p",
                        "-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "160k", "-movflags", "+faststart",
                        str(out)], timeout=60)
    if not ok and any(f.startswith("rubberband") for f in t_flt_extra):
        # Fallback if host ffmpeg was built without librubberband: keep volume balance without pitch shift
        ok = await ac._run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(with_h), "-i", str(with_t),
                            "-filter_complex", _build_fc(False), "-map", "[v]", "-map", "[a]",
                            "-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-pix_fmt", "yuv420p",
                            "-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "160k", "-movflags", "+faststart",
                            str(out)], timeout=60)
    return out if ok and out.is_file() and out.stat().st_size > 1000 else None
