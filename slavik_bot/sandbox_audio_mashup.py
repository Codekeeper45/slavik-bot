"""Audio Mashup, Multi-Voice Fish S3 Pro Free Dubbing & Voice Search mixin for Slavik's Docker Sandbox.

Extracted from sandbox_video_helpers.py to keep every module cleanly under 2,000 lines:
- `search_voices`: live Fish Audio catalog + verified TosterScript Neuroshow character cast lookup.
- `build_sentence_mashup`: visible-cut musical mashup with breathing pauses (`word_gap`, `phrase_pause`),
  smooth overlapping audio crossfades (`crossfade_ms`), cohesive vocal bus glue (`audio_glue`),
  unclipped top-left source jump badges, and bottom gold karaoke highlight.
- `build_multivoice_track`: multi-character Fish S3 Pro Free dialogue & narration track assembler.
- `dub_video`: one-call incoming video translator / multi-voice dubber with timed Cyrillic subtitles.
"""
from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Optional

try:
    from .sandbox_video_helpers import SandboxVideoHelpersMixin
except ImportError:  # standalone container execution: /app/sandbox_audio_mashup.py
    from sandbox_video_helpers import SandboxVideoHelpersMixin  # type: ignore[no-redef]


class SandboxAudioMashupMixin(SandboxVideoHelpersMixin):
    """Provides smooth sentence-mixing mashups, voice discovery, multi-voice TTS, and video dubbing."""

    def search_voices(self, query: str = "", language: str = "ru", limit: int = 8) -> dict[str, Any]:
        """Search Fish Audio voices (`s3-pro-free`) — automatically prioritizes verified TosterScript
        Neuroshow character voices (Тостер, Гемини, Гемма, Клод, Дипсик, Мистраль, ЧатГПТ, Грок,
        Кодекс, Чат Твича, ГигаЧат, Перплексити, ЯндексГПТ, Минимакс, Алиса) in fandom chats or by name."""
        return self._rpc_invoke(
            "search_voices",
            query=str(query or ""),
            language=str(language or "ru"),
            limit=max(1, min(20, int(limit or 8))),
        )

    def _render_mashup_overlay_rgba(
        self,
        width: int,
        height: int,
        *,
        word: str = "",
        line: str = "",
        source_label: str = "",
        clip_num: int = 0,
        total_clips: int = 0,
        show_source_badge: bool = True,
        show_lyric: bool = True,
    ) -> Any:
        """Render a transparent overlay keeping >=84% of the original video fully visible:
        compact top-left translucent source badge (`#03/16 · Видео… · 12:34`) with timestamp never clipped
        + bottom karaoke lyric strip highlighting the currently sung word in glowing gold."""
        from PIL import Image as _PILImage, ImageDraw as _PILDraw, ImageFont as _PILFont

        canvas = _PILImage.new("RGBA", (width, height), (0, 0, 0, 0))
        draw = _PILDraw.Draw(canvas)
        fp_bold = self._find_bold_font()

        # 1. Top-left compact translucent source badge so viewers SEE every video jump & timestamp
        lbl = str(source_label or "").strip()
        if show_source_badge and lbl:
            fs_b = max(14, min(26, int(height * 0.030)))
            f_b = _PILFont.truetype(fp_bold, fs_b) if fp_bold else _PILFont.load_default()
            prefix = f"#{clip_num:02d}/{total_clips:02d}  " if clip_num > 0 and total_clips > 0 else "▶  "
            max_badge_w = int(width * 0.56)
            if "·" in lbl:
                head_t, tail_t = lbl.rsplit("·", 1)
                head_t, tail_t = head_t.strip(), " · " + tail_t.strip()
            else:
                head_t, tail_t = lbl, ""
            badge_txt = prefix + head_t + tail_t
            while len(head_t) > 6 and draw.textbbox((0, 0), badge_txt, font=f_b)[2] > max_badge_w:
                head_t = head_t[:-2].rstrip()
                badge_txt = prefix + head_t + "…" + tail_t
            bb = draw.textbbox((0, 0), badge_txt, font=f_b)
            tw, th = bb[2] - bb[0], bb[3] - bb[1]
            pad_x, pad_y = max(12, fs_b // 2), max(6, fs_b // 3)
            x0, y0 = int(width * 0.022), int(height * 0.024)
            x1, y1 = min(width - x0, x0 + tw + pad_x * 2 + 10), y0 + th + pad_y * 2
            draw.rounded_rectangle([x0, y0, x1, y1], radius=10, fill=(10, 12, 20, 190), outline=(255, 196, 54, 210), width=2)
            accent_cols = [(255, 196, 54, 255), (64, 224, 255, 255), (255, 86, 118, 255), (120, 255, 150, 255)]
            ac = accent_cols[(max(1, clip_num) - 1) % len(accent_cols)]
            draw.rounded_rectangle([x0 + 4, y0 + 5, x0 + 10, y1 - 5], radius=3, fill=ac)
            draw.text((x0 + pad_x + 8, y0 + pad_y - 2), badge_txt, font=f_b, fill=(248, 250, 255, 255))

        # 2. Bottom karaoke lyric strip highlighting the exact sung word in gold
        ln_txt = str(line or "").strip()
        wd_txt = str(word or "").strip()
        if show_lyric and (ln_txt or wd_txt):
            bar_h = max(64, int(height * 0.135))
            draw.rectangle([0, height - bar_h, width, height], fill=(8, 10, 16, 178))
            draw.line([(0, height - bar_h), (width, height - bar_h)], fill=(255, 204, 64, 150), width=2)
            display_line = ln_txt or wd_txt
            fs_l = max(26, min(52, int(height * 0.056)))
            f_l = _PILFont.truetype(fp_bold, fs_l) if fp_bold else _PILFont.load_default()
            sw = max(2, fs_l // 12)
            while fs_l > 22:
                bb_all = draw.textbbox((0, 0), display_line, font=f_l, stroke_width=sw)
                if (bb_all[2] - bb_all[0]) <= int(width * 0.92):
                    break
                fs_l -= 3
                f_l = _PILFont.truetype(fp_bold, fs_l) if fp_bold else _PILFont.load_default()
                sw = max(2, fs_l // 12)

            toks = display_line.split()
            target_norm = re.sub(r"[^0-9a-zа-яё]", "", wd_txt.lower()).replace("ё", "е")
            sp_w = draw.textbbox((0, 0), " ", font=f_l)[2]
            tok_widths = [draw.textbbox((0, 0), tk, font=f_l, stroke_width=sw)[2] for tk in toks]
            total_w = sum(tok_widths) + sp_w * max(0, len(toks) - 1)
            cx = max(16, (width - total_w) // 2)
            cy = height - bar_h + max(8, (bar_h - fs_l) // 2 - 4)
            highlighted = False
            for tk, tw_i in zip(toks, tok_widths):
                tk_norm = re.sub(r"[^0-9a-zа-яё]", "", tk.lower()).replace("ё", "е")
                is_active = bool(target_norm and (tk_norm == target_norm or (not highlighted and target_norm in tk_norm)))
                if is_active:
                    highlighted = True
                    draw.rounded_rectangle(
                        [cx - 6, cy - 3, cx + tw_i + 6, cy + fs_l + 6],
                        radius=8, fill=(255, 196, 40, 56),
                    )
                    fill_c = (255, 224, 68, 255)
                else:
                    fill_c = (238, 242, 250, 225)
                draw.text((cx, cy), tk, font=f_l, fill=fill_c, stroke_width=sw, stroke_fill=(6, 6, 10, 245))
                cx += tw_i + sp_w
        return canvas

    def build_sentence_mashup(
        self,
        clips: list[dict[str, Any]],
        dst: Any,
        backing_audio_path: Any = "",
        backing_start: float = 0.0,
        width: int = 1280,
        height: int = 720,
        fps: int = 30,
        backing_vol: float = 0.30,
        voice_vol: float = 1.55,
        cut_flash: bool = True,
        show_source_badge: bool = True,
        show_lyric: bool = True,
        word_gap: float = 0.10,
        phrase_pause: float = 0.30,
        crossfade_ms: float = 40.0,
        audio_glue: bool = True,
        fade_out: float = 0.6,
        edge_fade_ms: float = 28.0,
    ) -> dict[str, Any]:
        """Assemble a smooth, visible-cut Sentence-Mixing Musical Mashup ("character sings a song"
        from out-of-context word clips across different videos WITHOUT hiding the original video!).

        Musical phrasing & audio smoothness:
        - `word_gap` (default 0.10s, Owner 08.12: words must not sound abrupt): natural breathing space after each cut word (holds final video frame
          cleanly while letting the backing melody breathe). Overridable per clip via `pause_after`.
        - `phrase_pause` (default 0.30s): automatic musical phrase pause whenever `line` changes between clips.
        - `crossfade_ms` (default 40ms): true overlapping audio `acrossfade` across adjacent word cuts so
          audio transitions glide smoothly without clicks or jarring hard cuts!
        - `audio_glue` (default True): cohesive vocal bus EQ + subtle room glue + dynamic leveling across
          the joined vocal track BEFORE gentle sidechain-ducking of the instrumental backing track."""
        if not clips:
            return {"ok": False, "error": "Пустой список клипов для build_sentence_mashup."}
        d_p = self._ws_resolve(dst)
        bg_p = self._ws_resolve(backing_audio_path) if str(backing_audio_path or "").strip() else None
        if bg_p is not None and not bg_p.is_file():
            bg_p = None

        w = max(320, int(width or 1280) // 2 * 2)
        h = max(240, int(height or 720) // 2 * 2)
        f = max(20, min(60, int(fps or 30)))
        t0 = time.monotonic()
        used_clips = list(clips[:48])
        n_total = len(used_clips)
        xf_sec = max(0.0, min(0.09, float(crossfade_ms or 0.0) / 1000.0))
        def_gap = max(0.0, min(0.6, float(word_gap or 0.0)))
        phr_gap = max(def_gap, min(1.2, float(phrase_pause or 0.0)))

        with tempfile.TemporaryDirectory(prefix="mashup_") as td:
            td_p = Path(td)
            v_segs: list[Path] = []
            a_segs: list[Path] = []
            seg_durs: list[float] = []
            seg_gaps: list[float] = []

            for idx, cl in enumerate(used_clips):
                if not isinstance(cl, dict) or not cl.get("src"):
                    return {"ok": False, "error": f"Клип #{idx + 1} без поля 'src'."}
                s_p = self._ws_resolve(cl["src"])
                if not s_p.is_file():
                    return {"ok": False, "error": f"Клип #{idx + 1} не найден: {s_p}"}
                s_info = self.probe_media(s_p)
                full_d = max(0.14, float(s_info.get("duration") or 0.5))
                st = max(0.0, float(cl.get("start_sec") or 0.0))
                en = float(cl.get("end_sec") or 0.0)
                pb = max(0.0, float(cl.get("pad_before") or 0.0))
                pa = max(0.0, float(cl.get("pad_after") or 0.0))
                if en > st + 0.04:
                    s0 = max(0.0, st - pb)
                    e0 = min(full_d, en + pa) if full_d > 0.2 else (en + pa)
                    raw_dur = max(0.14, e0 - s0)
                else:
                    s0 = st
                    raw_dur = max(0.14, full_d - s0)

                tgt_d = float(cl.get("target_dur") or 0.0)
                speed = max(0.72, min(1.42, raw_dur / tgt_d)) if tgt_d >= 0.16 else 1.0
                spoken_dur = max(0.16, raw_dur / speed)
                semi = max(-7.0, min(7.0, float(cl.get("pitch_semitones") or 0.0)))

                # Determine natural breathing pause after this word / song line
                if cl.get("pause_after") is not None:
                    gap = max(0.0, min(1.5, float(cl["pause_after"])))
                elif idx == n_total - 1:
                    # the closing fade lives in this tail only: over the last word it ate it (08.12 bench:
                    # «…но вы мафия» heard as «…но»)
                    gap = max(0.12, def_gap, min(1.0, float(fade_out or 0.0)))
                else:
                    cur_ln = str(cl.get("line") or "").strip().lower()
                    nxt_ln = str(used_clips[idx + 1].get("line") or "").strip().lower()
                    gap = phr_gap if (cur_ln and nxt_ln and cur_ln != nxt_ln) else def_gap

                # Compensate segment video duration by crossfade overlap so A/V stays 100% locked across all clips
                xf_trim = xf_sec if (xf_sec >= 0.008 and idx < n_total - 1) else 0.0
                v_delta = gap - xf_trim
                v_pad = max(0.0, v_delta)
                if idx == n_total - 1:
                    # the last picture outlasts the sound: the final mux is -shortest, and a video a crossfade and
                    # a few frames shorter cut the last word off (08.12, «…у нас будет свадь» with fade_out=0)
                    v_pad = gap + 0.25
                    total_seg_v = max(0.14, spoken_dur + v_pad)
                else:
                    # When gap < xf_trim, audio shortens by xf_trim: trim video to match so A/V never drifts
                    total_seg_v = max(0.12, spoken_dur + v_delta)
                total_seg_a = spoken_dur + gap

                ov_p = td_p / f"ov_{idx:02d}.png"
                has_ov = bool(show_source_badge or show_lyric)
                if has_ov:
                    ov_img = self._render_mashup_overlay_rgba(
                        w, h,
                        word=str(cl.get("word") or ""),
                        line=str(cl.get("line") or ""),
                        source_label=str(cl.get("source_label") or s_p.stem),
                        clip_num=idx + 1,
                        total_clips=n_total,
                        show_source_badge=show_source_badge,
                        show_lyric=show_lyric,
                    )
                    ov_img.save(ov_p)

                v_chain = (
                    f"[0:v]setpts=(PTS-STARTPTS)/{speed:.4f},fps={f},"
                    f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},setsar=1"
                )
                if v_pad > 0.01:
                    v_chain += f",tpad=stop_mode=clone:stop_duration={v_pad:.3f}"
                if cut_flash:
                    v_chain += ",eq=brightness=0.11:enable='lt(t,0.05)'"
                if has_ov:
                    v_chain += f"[base];[base][1:v]overlay=0:0:format=auto,trim=0:{total_seg_v:.3f},setpts=PTS-STARTPTS,format=yuv420p[vout]"
                else:
                    v_chain += f",trim=0:{total_seg_v:.3f},setpts=PTS-STARTPTS,format=yuv420p[vout]"

                # Smooth audio segment: gentle edge fade-in/out + silence tail for breathing pause
                ed_fade = min(max(0.002, float(edge_fade_ms or 0.0) / 1000.0), spoken_dur * 0.20)
                fade_out_st = max(0.0, spoken_dur - ed_fade)
                has_aud = bool(s_info.get("has_audio", True))
                if has_aud:
                    a_steps = [
                        "asetpts=PTS-STARTPTS",
                        "highpass=f=85",
                        "aresample=44100",
                        "aformat=sample_fmts=fltp:channel_layouts=stereo",
                    ]
                    if abs(semi) >= 0.15:
                        pf = 2.0 ** (semi / 12.0)
                        a_steps.append(f"asetrate={int(round(44100 * pf))}")
                        a_steps.append("aresample=44100")
                        eff_tempo = speed / pf
                    else:
                        eff_tempo = speed
                    while eff_tempo < 0.5:
                        a_steps.append("atempo=0.5")
                        eff_tempo /= 0.5
                    while eff_tempo > 2.0:
                        a_steps.append("atempo=2.0")
                        eff_tempo /= 2.0
                    if abs(eff_tempo - 1.0) >= 0.015:
                        a_steps.append(f"atempo={eff_tempo:.4f}")
                    # one gain per word to a common speech level (07.12: dynaudnorm on a 0.3 s clip pumps)
                    try:
                        import numpy as _np
                        _x = self._decode_f32(s_p, 16000, 1, s0, raw_dur)
                        _act = _x[_np.abs(_x) > 0.02] if getattr(_x, "size", 0) else _x
                        _rms = float(_np.sqrt(_np.mean(_act ** 2))) if getattr(_act, "size", 0) else 0.0
                        _gain_db = max(-12.0, min(18.0, -16.0 - 20.0 * _np.log10(_rms))) if _rms > 0 else 0.0
                    except Exception:
                        _gain_db = 0.0
                    a_steps += [
                        f"volume={_gain_db:.2f}dB",
                        f"afade=t=in:st=0:d={ed_fade:.3f}:curve=qsin",
                        f"afade=t=out:st={fade_out_st:.3f}:d={ed_fade:.3f}:curve=qsin",
                        f"apad=whole_dur={total_seg_a:.3f}",
                        f"atrim=0:{total_seg_a:.3f}",
                    ]
                    a_chain = "[0:a]" + ",".join(a_steps) + "[aout]"
                else:
                    a_chain = f"anullsrc=r=44100:cl=stereo:d={total_seg_a:.3f}[aout]"

                vseg_p = td_p / f"vseg_{idx:02d}.mkv"
                aseg_p = td_p / f"aseg_{idx:02d}.wav"
                cmd_seg: list[str] = []
                if s0 > 0.01:
                    cmd_seg += ["-ss", f"{s0:.3f}"]
                cmd_seg += ["-t", f"{raw_dur:.3f}", "-i", str(s_p)]
                if has_ov:
                    cmd_seg += ["-i", str(ov_p)]
                cmd_seg += [
                    "-filter_complex", f"{v_chain};{a_chain}",
                    "-map", "[vout]", "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p", "-threads", "2", str(vseg_p),
                    "-map", "[aout]", "-c:a", "pcm_s16le", "-ar", "44100", "-ac", "2", str(aseg_p),
                ]
                rr_s = self.ffmpeg_run(cmd_seg, timeout=60)
                if not rr_s["ok"]:
                    return {"ok": False, "error": f"Сбой рендера клипа #{idx + 1}: {rr_s.get('stderr_tail', '')[:220]}"}
                v_segs.append(vseg_p)
                a_segs.append(aseg_p)
                seg_durs.append(total_seg_a)
                seg_gaps.append(gap)

            # 1. Lossless video concat (crisp visible cuts + smooth frame holds during breathing pauses)
            list_p = td_p / "vconcat.txt"
            list_p.write_text("\n".join(f"file '{sp}'" for sp in v_segs), encoding="utf-8")
            vid_only = td_p / "mashup_video.mkv"
            rc_v = self.ffmpeg_run(["-f", "concat", "-safe", "0", "-i", str(list_p), "-c:v", "copy", str(vid_only)], timeout=90)
            if not rc_v["ok"]:
                return {**rc_v, "error": f"Ошибка склейки видео мешапа: {rc_v.get('stderr_tail', '')[:220]}"}

            # 2. Silky-smooth audio join with true overlapping acrossfade + studio vocal bus glue!
            aud_joined = td_p / "mashup_vocals.wav"
            a_inputs: list[str] = []
            for ap in a_segs:
                a_inputs += ["-i", str(ap)]
            if len(a_segs) == 1:
                a_fc = "[0:a]aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo[vbus]"
            elif xf_sec >= 0.008:
                # Overlap-add in numpy: a chain of ffmpeg acrossfade over short word segments drops most of them
                # (07.12, ffmpeg 7.0/7.1: 9 segments of 4.6 s came out 1.2-1.9 s — the «каша» in word mashups).
                import numpy as _np
                import wave as _wave
                bus = _np.zeros((0, 2), dtype=_np.float32)
                for ai, ap in enumerate(a_segs):
                    seg = self._decode_f32(ap, 44100, 2)
                    if getattr(seg, "size", 0) == 0:
                        continue
                    if bus.shape[0] == 0:
                        bus = seg.astype(_np.float32)
                        continue
                    eff_xf = min(xf_sec, max(0.008, min(seg_durs[ai - 1], seg_durs[ai]) * 0.25))
                    k = min(int(eff_xf * 44100), bus.shape[0], seg.shape[0])
                    if k > 1:
                        ramp = _np.sin(_np.linspace(0, _np.pi / 2, k, dtype=_np.float32))[:, None]
                        bus[-k:] = bus[-k:] * ramp[::-1] + seg[:k] * ramp
                        bus = _np.concatenate([bus, seg[k:]])
                    else:
                        bus = _np.concatenate([bus, seg])
                joined_raw = td_p / "mashup_joined_raw.wav"
                with _wave.open(str(joined_raw), "wb") as wf:
                    wf.setnchannels(2)
                    wf.setsampwidth(2)
                    wf.setframerate(44100)
                    wf.writeframes((_np.clip(bus, -1, 1) * 32767).astype("<i2").tobytes())
                a_inputs = ["-i", str(joined_raw)]
                a_fc = "[0:a]aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo[vbus]"
            else:
                cat_in = "".join(f"[{ai}:a]" for ai in range(len(a_segs)))
                a_fc = f"{cat_in}concat=n={len(a_segs)}:v=0:a=1[vbus]"

            if audio_glue:
                # Unified studio vocal bus: gentle tonal match + soft room cohesion + smooth leveling
                a_fc += ";[vbus]highpass=f=85,lowpass=f=9500,aecho=0.84:0.88:26:0.14,dynaudnorm=f=120:g=7:p=0.90:m=10[aout]"
            else:
                a_fc += ";[vbus]dynaudnorm=f=120:g=7:p=0.90:m=10[aout]"

            rc_a = self.ffmpeg_run(
                [*a_inputs, "-filter_complex", a_fc, "-map", "[aout]", "-c:a", "pcm_s16le", "-ar", "44100", "-ac", "2", str(aud_joined)],
                timeout=90,
            )
            if not rc_a["ok"]:
                return {**rc_a, "error": f"Ошибка сглаживания аудио мешапа: {rc_a.get('stderr_tail', '')[:220]}"}

            v_info = self.probe_media(vid_only)
            a_info = self.probe_media(aud_joined)
            total_dur = max(0.5, float(v_info.get("duration") or sum(seg_durs)))
            aud_dur = max(0.5, float(a_info.get("duration") or total_dur))
            fo = max(0.0, min(seg_gaps[-1] if seg_gaps else 0.0, float(fade_out or 0.0)))
            fade_ref_dur = total_dur if bg_p is not None else min(total_dur, aud_dur)
            fo_st = max(0.0, fade_ref_dur - fo)
            afade_s = f",afade=t=out:st={fo_st:.3f}:d={fo:.3f}" if fo >= 0.1 else ""

            # 3. Mix cohesive vocal bus smoothly over instrumental backing track (gentle sidechain ducking)
            if bg_p is not None:
                b_st = max(0.0, float(backing_start or 0.0))
                mix_args: list[str] = ["-i", str(vid_only), "-i", str(aud_joined)]
                if b_st > 0.02:
                    mix_args += ["-ss", f"{b_st:.3f}"]
                mix_args += ["-stream_loop", "-1", "-i", str(bg_p)]
                fc_mix = (
                    f"[1:a]aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo,"
                    f"apad=whole_dur={total_dur:.3f},atrim=0:{total_dur:.3f},volume={float(voice_vol):.2f},asplit=2[vo][sc];"
                    f"[2:a]atrim=0:{total_dur:.3f},asetpts=PTS-STARTPTS,aresample=44100,"
                    f"aformat=sample_fmts=fltp:channel_layouts=stereo,volume={float(backing_vol):.2f}[bg];"
                    f"[bg][sc]sidechaincompress=threshold=0.045:ratio=3.2:attack=18:release=260[ducked];"
                    f"[ducked][vo]amix=inputs=2:duration=first:dropout_transition=1,alimiter=limit=0.95{afade_s}[aout]"
                )
                mix_args += [
                    "-filter_complex", fc_mix,
                    "-map", "0:v:0", "-map", "[aout]",
                    "-c:v", "copy", "-c:a", "aac", "-b:a", "160k",
                    "-movflags", "+faststart", "-shortest", "-threads", "2", str(d_p),
                ]
            else:
                mix_args = [
                    "-i", str(vid_only), "-i", str(aud_joined),
                    "-filter_complex", f"[1:a]volume={float(voice_vol):.2f},alimiter=limit=0.95{afade_s}[aout]",
                    "-map", "0:v:0", "-map", "[aout]",
                    "-c:v", "copy", "-c:a", "aac", "-b:a", "160k",
                    "-movflags", "+faststart", "-shortest", "-threads", "2", str(d_p),
                ]
            rr_fin = self.ffmpeg_run(mix_args, timeout=120)
            if not rr_fin["ok"]:
                return {**rr_fin, "error": f"Ошибка финального сведения мешапа: {rr_fin.get('stderr_tail', '')[:220]}"}

        qa = self.preflight_verify_media(d_p, expect_audio=True)
        return {
            "ok": True,
            "path": str(d_p),
            "clips_count": len(v_segs),
            "word_gap": def_gap,
            "phrase_pause": phr_gap,
            "crossfade_ms": round(xf_sec * 1000.0, 1),
            "elapsed_sec": round(time.monotonic() - t0, 2),
            "preflight": qa,
            "info": qa.get("info") or self.probe_media(d_p),
        }

    def build_multivoice_track(
        self,
        lines: list[dict[str, Any]],
        dst: Any,
        gap_sec: float = 0.22,
        normalize: bool = True,
    ) -> dict[str, Any]:
        """Synthesize a multi-character Fish Audio (`s3-pro-free`) dialogue/narration track with
        exact sample-accurate 48kHz stereo NumPy PCM placement (ZERO FFmpeg adelay/amix collisions!).

        Each item in `lines`:
          {"speaker": "Гемини", "voice_id": "Гемини" | "<fish_hex_id>", "text": "[excited] ...",
           "style": "", "pace": "", "start_sec": None (optional exact start), "pause_after": 0.22}
        Returns {ok, path, duration, lines_count, timeline: [{speaker, voice_id, text, start_sec, end_sec}, ...]}."""
        import numpy as np
        import wave as _wave

        if not lines:
            return {"ok": False, "error": "Пустой список реплик для build_multivoice_track."}
        d_p = self._ws_resolve(dst)
        t0 = time.monotonic()
        def_gap = max(0.0, min(2.0, float(gap_sec or 0.0)))
        sr = 48000

        with tempfile.TemporaryDirectory(prefix="mvoice_") as td:
            td_p = Path(td)
            placed: list[tuple[Any, float, float, dict[str, Any]]] = []
            cursor = 0.0

            for idx, item in enumerate(lines[:24]):
                if not isinstance(item, dict):
                    continue
                txt = str(item.get("text") or "").strip()
                if not txt:
                    continue
                spk = str(item.get("speaker") or item.get("name") or f"Speaker{idx + 1}").strip()
                vid = str(item.get("voice_id") or item.get("voice") or spk).strip()
                fn_tmp = f"tmp_mv_{idx:02d}.ogg"
                res_tts = self.tts_to_file(
                    text=txt,
                    filename=fn_tmp,
                    voice_id=vid,
                    style=str(item.get("style") or ""),
                    scene=str(item.get("scene") or ""),
                    pace=str(item.get("pace") or ""),
                    accent=str(item.get("accent") or ""),
                )
                if not res_tts.get("ok") or not res_tts.get("path"):
                    return {"ok": False, "error": f"Сбой озвучки реплики #{idx + 1} ({spk}): {res_tts.get('error') or 'ошибка TTS'}"}
                src_p = self._ws_resolve(res_tts["path"])
                raw_wav = td_p / f"line_{idx:02d}.wav"
                rr_dec = self.ffmpeg_run(
                    ["-i", str(src_p), "-vn", "-ar", str(sr), "-ac", "2", "-c:a", "pcm_s16le", str(raw_wav)],
                    timeout=30,
                )
                try:
                    src_p.unlink(missing_ok=True)
                except OSError:
                    pass
                if not rr_dec["ok"] or not raw_wav.is_file():
                    return {"ok": False, "error": f"Сбой декодирования реплики #{idx + 1} ({spk})."}

                with _wave.open(str(raw_wav), "rb") as wf:
                    raw_bytes = wf.readframes(wf.getnframes())
                pcm = np.frombuffer(raw_bytes, dtype=np.int16).astype(np.float32).reshape(-1, 2) / 32768.0
                if pcm.shape[0] < int(sr * 0.05):
                    continue

                # Trim leading/trailing dead codec silence while keeping a 25ms natural cushion
                env = np.max(np.abs(pcm), axis=1)
                nz = np.flatnonzero(env > 0.004)
                if nz.size > 0:
                    pad_n = int(sr * 0.025)
                    i0 = max(0, int(nz[0]) - pad_n)
                    i1 = min(pcm.shape[0], int(nz[-1]) + pad_n)
                    pcm = pcm[i0:i1].copy()

                # Clean studio RMS normalization (-16 dBFS target, capped gain so quiet lines stay natural)
                if normalize and pcm.shape[0] > 0:
                    rms = float(np.sqrt(np.mean(pcm * pcm)))
                    if rms > 1e-4:
                        gain = min(3.2, max(0.35, 0.16 / rms))
                        pcm = pcm * gain
                    peak = float(np.max(np.abs(pcm)))
                    if peak > 0.90:
                        pcm = pcm * (0.90 / peak)

                # Smooth 12ms cosine fade-in/out to prevent edge clicks
                fade_n = min(int(sr * 0.012), pcm.shape[0] // 4)
                if fade_n > 2:
                    ramp = 0.5 * (1.0 - np.cos(np.linspace(0.0, np.pi, fade_n, dtype=np.float32)))[:, None]
                    pcm[:fade_n] *= ramp
                    pcm[-fade_n:] *= ramp[::-1]

                dur_p = max(0.10, pcm.shape[0] / float(sr))
                req_st = item.get("start_sec")
                st_t = max(cursor, float(req_st)) if req_st is not None else cursor
                en_t = st_t + dur_p
                pa = float(item["pause_after"]) if item.get("pause_after") is not None else def_gap
                cursor = en_t + max(0.0, pa)
                placed.append((pcm, st_t, en_t, {
                    "speaker": spk,
                    "voice_id": str(res_tts.get("voice") or vid),
                    "model": str(res_tts.get("model") or ""),
                    "text": txt,
                    "start_sec": round(st_t, 2),
                    "end_sec": round(en_t, 2),
                }))

            if not placed:
                return {"ok": False, "error": "Нет непустых реплик для озвучки."}

            total_dur = max(0.5, max(e for _, _, e, _ in placed) + 0.15)
            n_total = int(round(total_dur * sr)) + 1
            canvas = np.zeros((n_total, 2), dtype=np.float32)
            for pcm, st_t, _, _ in placed:
                s_idx = max(0, int(round(st_t * sr)))
                e_idx = min(n_total, s_idx + pcm.shape[0])
                if e_idx > s_idx:
                    canvas[s_idx:e_idx] += pcm[: e_idx - s_idx]

            # Gentle soft limiter (zero harsh digital clipping)
            peak_all = float(np.max(np.abs(canvas)))
            if peak_all > 0.94:
                canvas = np.tanh(canvas * (0.94 / peak_all) * 1.05) * 0.94
            out_i16 = np.clip(np.round(canvas * 32767.0), -32768, 32767).astype(np.int16)
            mix_wav = td_p / "multivoice_mix.wav"
            with _wave.open(str(mix_wav), "wb") as wf:
                wf.setnchannels(2)
                wf.setsampwidth(2)
                wf.setframerate(sr)
                wf.writeframes(out_i16.tobytes())

            ext_d = d_p.suffix.lower()
            codec_args = ["-c:a", "aac", "-b:a", "160k"] if ext_d in (".m4a", ".mp4") else (
                ["-c:a", "libmp3lame", "-b:a", "160k"] if ext_d == ".mp3" else
                ["-c:a", "pcm_s16le"] if ext_d == ".wav" else
                ["-c:a", "libopus", "-b:a", "64k"]
            )
            rr = self.ffmpeg_run(
                ["-i", str(mix_wav), *codec_args, "-ar", str(sr), "-ac", "2", str(d_p)],
                timeout=60,
            )
            if not rr["ok"]:
                return {**rr, "error": f"Ошибка кодирования многоголосой дорожки: {rr.get('stderr_tail', '')[:220]}"}

        info_out = self.probe_media(d_p)
        return {
            "ok": True,
            "path": str(d_p),
            "lines_count": len(placed),
            "duration": round(float(info_out.get("duration") or total_dur), 2),
            "elapsed_sec": round(time.monotonic() - t0, 2),
            "timeline": [meta for _, _, _, meta in placed],
            "info": info_out,
        }

    def dub_video(
        self,
        src_video: Any,
        lines: list[dict[str, Any]],
        dst: Any,
        mode: str = "duck",
        orig_vol: float = 0.14,
        voice_vol: float = 1.45,
        burn_subs: bool = True,
        gap_sec: float = 0.20,
    ) -> dict[str, Any]:
        """One-call incoming video translator / multi-voice dubber (Fish Audio `s3-pro-free`)!
        Synthesizes multi-character Russian/translated voice lines, ducks or replaces original video audio,
        optionally burns crisp Cyrillic subtitles synchronized to each spoken line, and runs preflight QA."""
        s_p = self._ws_resolve(src_video)
        if not s_p.is_file():
            return {"ok": False, "error": f"Исходное видео не найдено: {s_p}"}
        d_p = self._ws_resolve(dst)
        t0 = time.monotonic()

        with tempfile.TemporaryDirectory(prefix="dub_") as td:
            td_p = Path(td)
            mv_path = self._ws_resolve("tmp_dub_voices.ogg")
            mv = self.build_multivoice_track(lines, mv_path, gap_sec=gap_sec, normalize=True)
            if not mv.get("ok"):
                return mv

            # Mix multi-voice dub track over original video (duck original audio by new dub voice or replace cleanly)
            mixed_p = td_p / "dub_mixed.mp4" if burn_subs else d_p
            v_info = self.probe_media(s_p)
            v_dur = max(0.5, float(v_info.get("duration") or mv.get("duration") or 5.0))
            has_orig_a = bool(v_info.get("has_audio", False))
            m_low = str(mode or "duck").strip().lower()
            if m_low == "replace" or not has_orig_a:
                fc_dub = (
                    f"[1:a]aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo,"
                    f"apad=whole_dur={v_dur:.3f},atrim=0:{v_dur:.3f},volume={float(voice_vol):.2f},alimiter=limit=0.95[aout]"
                )
            else:
                fc_dub = (
                    f"[0:a]aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo,"
                    f"volume={float(orig_vol):.2f}[orig];"
                    f"[1:a]aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo,"
                    f"apad=whole_dur={v_dur:.3f},atrim=0:{v_dur:.3f},volume={float(voice_vol):.2f},asplit=2[vo][sc];"
                    f"[orig][sc]sidechaincompress=threshold=0.025:ratio=6:attack=15:release=280[ducked];"
                    f"[ducked][vo]amix=inputs=2:duration=first:dropout_transition=1,alimiter=limit=0.95[aout]"
                )
            rr_mix = self.ffmpeg_run(
                [
                    "-i", str(s_p), "-i", str(mv_path),
                    "-filter_complex", fc_dub,
                    "-map", "0:v:0", "-map", "[aout]",
                    "-c:v", "copy", "-c:a", "aac", "-b:a", "160k",
                    "-movflags", "+faststart", "-shortest", "-threads", "2", str(mixed_p),
                ],
                timeout=120,
            )
            try:
                mv_path.unlink(missing_ok=True)
            except OSError:
                pass
            if not rr_mix["ok"]:
                return {**rr_mix, "error": f"Ошибка сведения дубляжа: {rr_mix.get('stderr_tail', '')[:220]}"}

            if burn_subs:
                sub_cues: list[tuple[float, float, str]] = []
                tl_items = mv.get("timeline") or []
                multi_spk = len({x.get("speaker") for x in tl_items}) > 1
                for seg in tl_items:
                    clean_txt = re.sub(r"\[[^\]]{1,30}\]\s*", "", str(seg.get("text") or "")).strip()
                    if not clean_txt:
                        continue
                    spk_tag = f"{seg['speaker']}: " if multi_spk else ""
                    sub_cues.append((float(seg["start_sec"]), float(seg["end_sec"]), f"{spk_tag}{clean_txt}"))
                if sub_cues:
                    rr_sub = self.burn_subtitles(mixed_p, d_p, sub_cues)
                    if not rr_sub.get("ok"):
                        d_p.write_bytes(mixed_p.read_bytes())
                else:
                    d_p.write_bytes(mixed_p.read_bytes())

        qa = self.preflight_verify_media(d_p, expect_audio=True)
        return {
            "ok": True,
            "path": str(d_p),
            "lines_count": mv.get("lines_count", 0),
            "timeline": mv.get("timeline", []),
            "elapsed_sec": round(time.monotonic() - t0, 2),
            "preflight": qa,
            "info": qa.get("info") or self.probe_media(d_p),
        }

    # ------------------------------------------------------------------
    # Word mashups from the TosterScript archive (07.12): exact words, ear check, TTS for the gaps, songs on beat
    # ------------------------------------------------------------------

    def fetch_archive_words(
        self,
        text: str = "",
        speaker: str = "",
        lines: Optional[list[dict[str, str]]] = None,
        tts_fill: bool = True,
        verify: bool = True,
        fresh: bool = False,
    ) -> dict[str, Any]:
        """ONE call for a whole phrase or dialogue from the TosterScript archive: every word as its own MP4 clip in
        /workspace, in order, cut on exact word boundaries, HEARD by STT (a clip with a piece of a neighbour word is
        trimmed or replaced by another occurrence), words the character never said voiced by TTS in that
        character's Fish voice over their still frame. ~30-60 s for a phrase.
        text+speaker for one character, or lines=[{"speaker": "Мистраль", "text": "..."}, {"speaker": "Тостер", ...}].
        Result: {"clips": [{src, word, line, speaker, kind: 'archive'|'tts', link, heard, check, source_label}],
        "voiced_by_tts", "not_made", "ear_check"} — pass clips straight to build_sentence_mashup / build_song_mashup.
        fresh=True: «другие моменты» — skips the clips of this chat's previous mashup where a word has others."""
        return self._rpc_invoke(
            "fetch_archive_words",
            text=str(text or ""),
            speaker=str(speaker or ""),
            lines=[{"speaker": str(x.get("speaker") or ""), "text": str(x.get("text") or "")}
                   for x in (lines or []) if isinstance(x, dict)],
            tts_fill=bool(tts_fill),
            verify=bool(verify),
            fresh=bool(fresh),
        )

    def trim_to_words(self, path: str, text: str, dst: str = "") -> dict[str, Any]:
        """Cut ANY clip (a download_media piece, a phrase you cut yourself) to exactly the words `text` by speech
        recognition word timestamps: no pieces of neighbour words, quiet endings kept, soft edges, heard again.
        Use it on every hand-cut word or phrase before concat. -> {"ok", "path", "cut", "heard", "check"}."""
        return self._rpc_invoke("trim_to_words", path=str(path), text=str(text or ""), dst=str(dst or ""))

    def fetch_synced_lyrics(self, title: str, artist: str = "") -> dict[str, Any]:
        """Line-timed lyrics (LRC) of a song from LRCLIB: {"lines": [{"t": sec, "text": ...}], "duration": sec}.
        Times are for the original release: check them against your downloaded track (durations should match)."""
        return self._rpc_invoke("fetch_synced_lyrics", title=str(title or ""), artist=str(artist or ""))

    def mark_bad_archive_clip(self, video_id: str, start_sec: float, speaker: str, reason: str = "") -> dict[str, Any]:
        """Persist a verified mislabeled toster.db bubble (e.g. Mimo under Kimi's label) into bad_speakers.json
        so neither fast mashups nor video_director pick it again."""
        return self._rpc_invoke(
            "mark_bad_archive_clip",
            video_id=str(video_id or ""),
            start_sec=float(start_sec or 0.0),
            speaker=str(speaker or ""),
            reason=str(reason or ""),
        )

    def verify_mashup_speakers(self, clips: list[dict[str, Any]]) -> dict[str, Any]:
        """Fast 1-sheet visual check of archive clip speaker nameplates under speech bubble tails."""
        return self._rpc_invoke("verify_mashup_speakers", clips=list(clips or []))

    def load_mashup_clips(self, msg_id: int = 0) -> dict[str, Any]:
        """Load saved *_clips.json of a previously sent mashup in /workspace for 15-second targeted edits
        (replacing one clip, changing music/gaps, etc.) without re-searching the entire archive."""
        import json as _js
        ws = self._ws_resolve(".")
        mf_p = ws / "mashup_manifest.json"
        chosen: Optional[dict[str, Any]] = None
        if mf_p.is_file():
            try:
                rows = _js.loads(mf_p.read_text(encoding="utf-8"))
                if isinstance(rows, list) and rows:
                    if int(msg_id or 0) > 0:
                        chosen = next((r for r in reversed(rows) if isinstance(r, dict) and int(r.get("sent_msg_id") or 0) == int(msg_id)), None)
                    if chosen is None:
                        chosen = next((r for r in reversed(rows) if isinstance(r, dict) and r.get("clips_json")), None)
            except Exception:
                chosen = None
        cj_path: Optional[Path] = None
        if chosen and chosen.get("clips_json"):
            cand = self._ws_resolve(str(chosen["clips_json"]))
            if cand.is_file():
                cj_path = cand
        if cj_path is None:
            cands = sorted((p for p in ws.glob("*_clips.json") if p.is_file()), key=lambda p: p.stat().st_mtime, reverse=True)
            if cands:
                cj_path = cands[0]
        if cj_path is None:
            return {"ok": False, "error": "в /workspace нет сохранённого *_clips.json для правки"}
        try:
            clips = _js.loads(cj_path.read_text(encoding="utf-8"))
        except Exception as e:
            return {"ok": False, "error": f"не удалось прочитать {cj_path.name}: {e}"}
        if not isinstance(clips, list):
            return {"ok": False, "error": f"повреждён формат {cj_path.name}"}
        # Report which clip files still exist on disk so the director replaces only missing/edited ones
        live_clips = [c for c in clips if isinstance(c, dict)]
        missing_files = [i for i, c in enumerate(live_clips) if not c.get("src") or not self._ws_resolve(str(c["src"])).is_file()]
        return {
            "ok": True,
            "clips_json": f"/workspace/{cj_path.name}",
            "video": f"/workspace/{chosen['video']}" if (chosen and chosen.get("video")) else "",
            "sent_msg_id": int((chosen or {}).get("sent_msg_id") or 0),
            "clips": live_clips,
            "missing_files": missing_files,
        }

    @staticmethod
    def _decode_f32(path: Any, sr: int = 48000, ch: int = 1, start: float = 0.0, dur: float = 0.0) -> Any:
        import numpy as np
        ff = shutil.which("ffmpeg") or "/usr/bin/ffmpeg"
        cmd = [ff, "-nostdin", "-v", "error"]
        if start > 0.001:
            cmd += ["-ss", f"{start:.3f}"]
        cmd += ["-i", str(path)]
        if dur > 0.001:
            cmd += ["-t", f"{dur:.3f}"]
        cmd += ["-vn", "-ac", str(ch), "-ar", str(sr), "-f", "f32le", "-"]
        r = subprocess.run(cmd, capture_output=True, timeout=120)
        x = np.frombuffer(r.stdout, dtype=np.float32)
        return x.reshape(-1, ch) if ch > 1 else x

    @staticmethod
    def _f0_median(x: Any, sr: int) -> float:
        """Median pitch (Hz) of voiced 40 ms frames by a plain YIN; 0 when nothing is clearly voiced."""
        import numpy as np
        w, hop = int(0.04 * sr), int(0.01 * sr)
        tmin, tmax = int(sr / 900), int(sr / 70)
        f0s = []
        for i in range(0, max(0, len(x) - w - tmax), hop):
            fr = x[i:i + w + tmax].astype(np.float64)
            if float(np.sqrt(np.mean(fr[:w] ** 2))) < 0.01:
                continue
            d = np.array([np.sum((fr[:w] - fr[t:t + w]) ** 2) for t in range(1, tmax)])
            cmnd = d * np.arange(1, tmax) / (np.cumsum(d) + 1e-12)
            cand = np.flatnonzero(cmnd[tmin:] < 0.15)
            if cand.size:
                f0s.append(sr / float(tmin + cand[0] + 1))
        return float(np.median(f0s)) if len(f0s) >= 3 else 0.0

    def build_song_mashup(
        self,
        clips: list[dict[str, Any]],
        song_path: Any,
        dst: Any,
        lyrics: Optional[list[dict[str, Any]]] = None,
        song_start: float = 0.0,
        song_end: float = 0.0,
        minus_path: Any = "",
        karaoke_fallback: bool = True,
        melody: bool = False,
        grid: float = 0.5,
        voice_db: float = -14.0,
        music_db: float = -20.0,
        width: int = 1280,
        height: int = 720,
        show_lyric: bool = True,
        show_source_badge: bool = False,
        beat_zoom: bool = True,
    ) -> dict[str, Any]:
        """A character SINGS: archive word clips (fetch_archive_words) placed ON THE SONG'S RHYTHM.

        - Timing: each lyric line [{"t": sec in song_path, "text": ...}] (fetch_synced_lyrics, shifted to your
          track) spans until the next line; its words get slots by syllables, slot starts snapped to the beat grid
          (detect_beats BPM + phase, `grid`=0.5 → half beats). Without lyrics: one word per grid step from
          song_start, a new line every 4 beats.
        - Each word's ONSET (first loud 10 ms) lands exactly on its slot; it is stretched to the slot by rubberband
          (tempo 0.8-1.3, timbre kept), never cut mid-word.
        - melody=True: each word is pitch-shifted to the median pitch of the song's vocal in its slot (±7
          semitones, nearest octave): the character sings the tune instead of talking over it. Needs the original
          (with vocal) as song_path; give minus_path for the backing.
        - Backing: minus_path if given (offset found by cross-correlation with song_path), else the song with the
          centre (lead vocal) removed when karaoke_fallback, else the song as is under the voice.
        - Video: each word's own clip during its slot, last frame held until the next word, karaoke line below.
        Returns {"ok", "path", "slots": [{word, t, len, stretch, semitones}], ...}."""
        import numpy as np
        from PIL import Image as _Im

        if not clips:
            return {"ok": False, "error": "Пустой список клипов"}
        sp = self._ws_resolve(song_path)
        if not sp.is_file():
            return {"ok": False, "error": f"Песня не найдена: {sp}"}
        d_p = self._ws_resolve(dst)
        sr = 48000
        t0 = time.monotonic()
        clips = [c for c in clips if isinstance(c, dict) and c.get("src")][:64]
        n = len(clips)
        if not n:
            return {"ok": False, "error": "Нет валидных клипов с полем 'src'"}
        song_info = self.probe_media(sp)
        song_dur = float(song_info.get("duration") or 0.0)

        # -- beat grid
        bt = self.detect_beats(sp, start_sec=max(0.0, song_start - 4.0),
                               end_sec=(song_end + 2.0) if song_end > song_start else 0.0)
        bpm = float(bt.get("bpm") or 120.0) if bt.get("ok", True) else 120.0
        bpm = bpm * 2 if bpm < 70 else (bpm / 2 if bpm > 190 else bpm)
        period = 60.0 / bpm
        step = period * max(0.25, min(1.0, float(grid or 0.5)))
        onsets = np.array(bt.get("beats") or [], dtype=np.float64)
        phase = 0.0
        if onsets.size >= 4:
            cands = np.linspace(0, period, 48, endpoint=False)
            cost = [np.mean(np.abs(((onsets - c + period / 2) % period) - period / 2)) for c in cands]
            phase = float(cands[int(np.argmin(cost))])
            # refine period and phase by a least-squares line through the onsets near the grid (a median-IOI BPM is
            # a few % off and the grid drifts by a word over a chorus)
            for _ in range(3):
                k = np.round((onsets - phase) / period)
                near = np.abs(onsets - (phase + k * period)) < period * 0.2
                if near.sum() < 4 or np.ptp(k[near]) < 3:
                    break
                b, a = np.polyfit(k[near], onsets[near], 1)
                if not (0.8 * period < b < 1.25 * period):
                    break
                period, phase = float(b), float(a) % float(b)
            bpm = 60.0 / period
            step = period * max(0.25, min(1.0, float(grid or 0.5)))

        def snap(t: float) -> float:
            return phase + round((t - phase) / step) * step

        def syl(w: str) -> int:
            return max(1, sum(ch in "аеёиоуыэюяaeiouy" for ch in w.lower()))

        # -- slots
        slots: list[tuple[float, float]] = []
        lines_used: list[str] = []
        if lyrics:
            lines = sorted(({"t": float(x.get("t") or 0.0), "text": str(x.get("text") or "")} for x in lyrics
                            if isinstance(x, dict)), key=lambda x: x["t"])
            # assign clips to lines in order by word count
            line_words: list[list[int]] = [[] for _ in lines]
            ci = 0
            for li, ln in enumerate(lines):
                k = len([w for w in ln["text"].split() if any(ch.isalnum() for ch in w)])
                for _ in range(k):
                    if ci < n:
                        line_words[li].append(ci)
                        ci += 1
            if ci < n and lines:
                line_words[-1] += list(range(ci, n))
            for li, ids in enumerate(line_words):
                if not ids:
                    continue
                a = lines[li]["t"]
                b = lines[li + 1]["t"] if li + 1 < len(lines) else a + max(2.0, 0.42 * len(ids))
                span = max(0.3 * len(ids), (b - a) * 0.88)
                weights = [syl(str(clips[i].get("word") or "")) for i in ids]
                acc = a
                for i, wgt in zip(ids, weights):
                    slots.append((snap(acc), 0.0))
                    acc += span * wgt / sum(weights)
                lines_used += [lines[li]["text"]] * len(ids)
        else:
            t = snap(song_start or (bt.get("drop_sec") or 0.0))
            for i in range(n):
                slots.append((t, 0.0))
                t += step * (2 if syl(str(clips[i].get("word") or "")) >= 3 else 1)
                if i % 4 == 3:
                    t += step
                lines_used.append(str(clips[i].get("line") or ""))
        # monotonic starts, lengths to the next start
        starts = []
        for s, _ in slots:
            starts.append(max(s, starts[-1] + 0.16) if starts else s)
        tail = starts[-1] + max(step * 2, 0.6)
        lens = [(starts[i + 1] if i + 1 < n else tail) - starts[i] for i in range(n)]
        tl0 = max(0.0, starts[0] - 0.6)                 # timeline starts a little before the first word
        tl_end = tail + 0.8
        total = tl_end - tl0

        with tempfile.TemporaryDirectory(prefix="song_") as td:
            tdp = Path(td)
            vox = np.zeros(int(total * sr) + sr, dtype=np.float32)
            report = []
            for i, cl in enumerate(clips):
                src = self._ws_resolve(cl["src"])
                x = self._decode_f32(src, sr)
                if x.size < 400:
                    continue
                # onset = first 10 ms frame within 18 dB of the clip's peak frame
                fr = x[: len(x) // 480 * 480].reshape(-1, 480)
                e = 10 * np.log10((fr ** 2).mean(axis=1) + 1e-10)
                on_i = int(np.flatnonzero(e > e.max() - 18)[0]) if e.size else 0
                onset = on_i * 0.01
                body = len(x) / sr - onset
                slot_len = max(0.12, lens[i] - 0.04)
                stretch = max(0.8, min(1.3, slot_len / max(0.08, body))) if body > slot_len or body < slot_len * 0.7 else 1.0
                semis = 0.0
                if melody:
                    seg = self._decode_f32(sp, 16000, 1, starts[i], min(lens[i], 1.2))
                    f_song = self._f0_median(seg, 16000) if seg.size else 0.0
                    f_word = self._f0_median(self._decode_f32(src, 16000), 16000)
                    if f_song > 0 and f_word > 0:
                        semis = 12 * float(np.log2(f_song / f_word))
                        semis -= 12 * round(semis / 12) if abs(semis) > 7 else 0
                        semis = max(-7.0, min(7.0, semis))
                af = ["highpass=f=85"]
                if abs(stretch - 1.0) > 0.02 or abs(semis) > 0.3:
                    af.append(f"rubberband=tempo={1.0 / stretch:.4f}:pitch={2 ** (semis / 12):.4f}:transients=crisp:formant=preserved")
                proc = tdp / f"w{i:02d}.f32"
                rr = self.ffmpeg_run(["-ss", f"{max(0.0, onset - 0.015):.3f}", "-i", str(src), "-vn",
                                      "-af", ",".join(af),
                                      "-ac", "1", "-ar", str(sr), "-f", "f32le", str(proc)], timeout=60)
                if (not rr["ok"] or not proc.is_file()) and len(af) > 1:
                    # Fallback if librubberband isn't available: still keep clean highpass vocal cut
                    rr = self.ffmpeg_run(["-ss", f"{max(0.0, onset - 0.015):.3f}", "-i", str(src), "-vn",
                                          "-af", "highpass=f=85",
                                          "-ac", "1", "-ar", str(sr), "-f", "f32le", str(proc)], timeout=60)
                if not rr["ok"] or not proc.is_file():
                    continue
                y = np.fromfile(proc, dtype=np.float32)
                act = y[np.abs(y) > 0.02]
                rms = float(np.sqrt(np.mean(act ** 2))) if act.size else 0.0
                if rms > 0:
                    y = y * (10 ** (voice_db / 20) / rms)
                maxlen = int((lens[i] + 0.05) * sr)
                y = y[:maxlen]
                fade = min(len(y), int(0.012 * sr))
                if fade:
                    y[-fade:] *= np.linspace(1, 0, fade)
                pos = int((starts[i] - 0.015 - tl0) * sr)
                pos = max(0, pos)
                vox[pos:pos + len(y)] += y[: max(0, len(vox) - pos)]
                report.append({"word": cl.get("word"), "t": round(starts[i], 3), "len": round(lens[i], 3),
                               "stretch": round(stretch, 3), "semitones": round(semis, 2),
                               "kind": cl.get("kind", "archive")})

            # backing
            mus = None
            if str(minus_path or "").strip() and self._ws_resolve(minus_path).is_file():
                mp = self._ws_resolve(minus_path)
                ref = self._decode_f32(sp, 2000, 1, 0, min(song_dur, 240) or 240)
                mm = self._decode_f32(mp, 2000, 1, 0, min(song_dur, 240) or 240)
                off = 0.0
                if ref.size > 4000 and mm.size > 4000:
                    env = lambda z: np.convolve(np.abs(z), np.ones(40) / 40, mode="same")[::20]  # noqa: E731
                    ra, ma = env(ref), env(mm)
                    ra, ma = ra - ra.mean(), ma - ma.mean()
                    k = min(len(ra), len(ma))
                    # O(N log N) FFT cross-correlation (replaces O(N^2) np.correlate on 24k samples)
                    n_fft = 1 << (2 * k - 1).bit_length()
                    cc_circ = np.fft.irfft(np.fft.rfft(ra[:k], n_fft) * np.conj(np.fft.rfft(ma[:k], n_fft)), n_fft)
                    cc = np.concatenate([cc_circ[-(k - 1):], cc_circ[:k]])
                    lag = int(np.argmax(cc)) - (k - 1)
                    if abs(lag) <= 2000:               # ±20 s at 100 Hz envelope
                        off = lag / 100.0
                mus = self._decode_f32(mp, sr, 2, max(0.0, tl0 - off), total)
            else:
                mus = self._decode_f32(sp, sr, 2, tl0, total)
                if karaoke_fallback and mus.ndim == 2 and mus.shape[0] > 0:
                    mid = mus.mean(axis=1)
                    side = (mus[:, 0] - mus[:, 1]) / 2
                    # keep the bass of the mid (kick, bass line), drop the rest of the centre (lead vocal)
                    k = 96
                    bass = np.convolve(mid, np.ones(k) / k, mode="same")
                    mus = np.stack([side + bass, -side + bass], axis=1).astype(np.float32)
            if mus is None or mus.size == 0:
                mus = np.zeros((len(vox), 2), dtype=np.float32)
            m_rms = float(np.sqrt(np.mean(mus ** 2))) or 1.0
            mus = mus * (10 ** (music_db / 20) / m_rms)
            L = max(len(vox), mus.shape[0])
            mix = np.zeros((L, 2), dtype=np.float32)
            mix[: mus.shape[0]] += mus
            # duck the music a little under the voice
            env = np.convolve(np.abs(vox), np.ones(2400) / 2400, mode="same")
            duck = 1.0 - 0.45 * np.clip(env / (env.max() + 1e-9) * 3, 0, 1)
            mix[: len(duck)] *= duck[:, None]
            mix[: len(vox)] += vox[:, None]
            mix = np.tanh(mix * 1.1) / np.tanh(1.1)
            out_n = max(1, min(mix.shape[0], int(total * sr)))
            mix_out = mix[:out_n].copy()
            fo = min(out_n, int(min(0.8, total * 0.2) * sr))
            if fo > 0:
                mix_out[-fo:] *= np.linspace(1.0, 0.0, fo, dtype=np.float32)[:, None]
            wav_p = tdp / "mix.wav"
            import wave as _wave
            pcm16 = (np.clip(mix_out, -1.0, 1.0) * 32767).astype("<i2")
            with _wave.open(str(wav_p), "wb") as wf:
                wf.setnchannels(2)
                wf.setsampwidth(2)
                wf.setframerate(sr)
                wf.writeframes(pcm16.tobytes())

            # video: each clip through its slot, last frame held
            w = max(320, int(width or 1280) // 2 * 2)
            h = max(240, int(height or 720) // 2 * 2)
            segs = []
            for i, cl in enumerate(clips):
                seg_start = tl0 if i == 0 else starts[i]
                seg_len = (starts[i + 1] if i + 1 < n else tl_end) - seg_start
                src = self._ws_resolve(cl["src"])
                ov = tdp / f"ov{i:02d}.png"
                has_ov = bool(show_lyric or show_source_badge)
                if has_ov:
                    img = self._render_mashup_overlay_rgba(w, h, word=str(cl.get("word") or ""),
                                                           line=lines_used[i] if i < len(lines_used) else "",
                                                           source_label=str(cl.get("source_label") or ""),
                                                           clip_num=i + 1, total_clips=n,
                                                           show_source_badge=show_source_badge, show_lyric=show_lyric)
                    if isinstance(img, _Im.Image):
                        img.save(ov)
                    else:
                        has_ov = False
                zoom_expr = (
                    f",scale=w=trunc({w}*(1+0.07*exp(-t*10)+0.02)/2)*2:h=trunc({h}*(1+0.07*exp(-t*10)+0.02)/2)*2:eval=frame,"
                    f"crop={w}:{h}"
                    if beat_zoom else ""
                )
                vf = (f"[0:v]fps=30,scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h}{zoom_expr},setsar=1,"
                      f"tpad=stop_mode=clone:stop_duration={seg_len + 1:.3f}")
                vf += (f"[b];[b][1:v]overlay=0:0,trim=0:{seg_len:.3f},setpts=PTS-STARTPTS,format=yuv420p[v]" if has_ov
                       else f",trim=0:{seg_len:.3f},setpts=PTS-STARTPTS,format=yuv420p[v]")
                out = tdp / f"v{i:02d}.mp4"
                rr = self.ffmpeg_run(["-i", str(src), *(["-i", str(ov)] if has_ov else []), "-filter_complex", vf,
                                      "-map", "[v]", "-an", "-c:v", "libx264", "-preset", "veryfast", "-crf", "21",
                                      "-r", "30", str(out)], timeout=90)
                if not rr["ok"]:
                    return {"ok": False, "error": f"сбой видеосегмента #{i + 1}: {rr.get('stderr_tail', '')[-220:]}"}
                segs.append(out)
            if not segs:
                return {"ok": False, "error": "не удалось отрисовать видео ни одного слова"}
            lst = tdp / "list.txt"
            lst.write_text("".join(f"file '{p}'\n" for p in segs), encoding="utf-8")
            rr = self.ffmpeg_run(["-f", "concat", "-safe", "0", "-i", str(lst), "-i", str(wav_p), "-map", "0:v:0",
                                  "-map", "1:a:0", "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-shortest",
                                  "-movflags", "+faststart", str(d_p)], timeout=180)
            if not rr["ok"]:
                return {"ok": False, "error": f"сведение: {rr.get('stderr_tail', '')[-300:]}"}
        qa = self.preflight_verify_media(d_p, expect_audio=True)
        return {"ok": True, "path": str(d_p), "bpm": round(bpm, 1), "grid_step": round(step, 3),
                "slots": report, "duration": round(total, 2), "elapsed_sec": round(time.monotonic() - t0, 1),
                "preflight": qa}

    def verify_mashup(self, path: Any, expected_text: str) -> dict[str, Any]:
        """Ear check of a finished mashup: STT of its audio vs the words it should say ({"heard", "matched",
        "missing", "extra", "score"}) and leftover speech inside the pauses between words. score >= 0.8 is good;
        fix what `missing`/`extra` name (another occurrence, trim) and build again."""
        import difflib as _dl
        import re as _re
        p = self._ws_resolve(path)
        aud = self._ws_resolve(f"tmp_verify_{uuid.uuid4().hex[:6]}.ogg")
        try:
            rr = self.ffmpeg_run(["-i", str(p), "-vn", "-ac", "1", "-ar", "24000", "-c:a", "libopus", "-b:a", "48k", str(aud)],
                                 timeout=60)
            heard = str(self._rpc_invoke("transcribe_audio", target=str(aud)) or "") if rr["ok"] else ""
        finally:
            try:
                aud.unlink(missing_ok=True)
            except OSError:
                pass
        tok = lambda s: _re.findall(r"[0-9a-zа-яё]+", s.lower().replace("ё", "е"))  # noqa: E731
        exp, got = tok(expected_text), tok(heard)
        sm = _dl.SequenceMatcher(None, exp, got)
        matched = sum(b.size for b in sm.get_matching_blocks())
        missing = [w for tag, i1, i2, _j1, _j2 in sm.get_opcodes() if tag in ("delete", "replace") for w in exp[i1:i2]]
        extra = [w for tag, _i1, _i2, j1, j2 in sm.get_opcodes() if tag in ("insert", "replace") for w in got[j1:j2]]
        return {"heard": heard, "matched": matched, "expected": len(exp), "missing": missing, "extra": extra,
                "score": round(matched / max(1, len(exp)), 2)}
