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

from contextlib import ExitStack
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

    @staticmethod
    def _tok_norm(text: str) -> str:
        return re.sub(r"[^0-9a-zа-яё]", "", str(text or "").lower()).replace("ё", "е")

    @classmethod
    def _plan_karaoke_windows(
        cls,
        clips: list[dict[str, Any]],
        lines_override: Optional[list[str]] = None,
        max_words: int = 8,
        max_chars: int = 50,
    ) -> list[tuple[str, tuple[int, int]]]:
        """Map every clip index to `(window_text, (active_start_tok, active_end_tok))`.

        Fixes three structural bugs on long monologues & phrase clips:
        1. Long lines are split into natural sentence/phrase windows (~4-8 words, <=50 chars) instead of
           cramming 25+ words onto one clipped off-screen strip.
        2. Multi-word phrase clips (e.g. `"в моей"`, `"когда ты"`, `"Я люблю"`) highlight ALL their words
           together as one contiguous span.
        3. Repeated words (`"Мелони"`, `"я"`, `"ты"`) track a monotonic cursor so ONLY the exact current
           occurrence lights up in gold, with clear left-to-right progress (spoken -> active -> upcoming).
        """
        import difflib as _dl

        n = len(clips)
        if n == 0:
            return []
        result: list[tuple[str, tuple[int, int]]] = [("", (0, 0))] * n

        # Group contiguous clips sharing the same (line, speaker) run
        runs: list[tuple[str, list[int]]] = []
        for idx, cl in enumerate(clips):
            ln_s = (
                str(lines_override[idx] or "").strip()
                if lines_override is not None and idx < len(lines_override)
                else str(cl.get("line") or "").strip()
            )
            spk_s = str(cl.get("speaker") or "").strip().lower()
            key = (ln_s, spk_s)
            if runs and runs[-1][0] == key:
                runs[-1][1].append(idx)
            else:
                runs.append((key, [idx]))

        def _split_long_span(toks: list[str], lo: int, hi: int) -> list[tuple[int, int]]:
            sub = toks[lo:hi]
            if not sub:
                return []
            if len(sub) <= max_words and len(" ".join(sub)) <= max_chars:
                return [(lo, hi)]
            # Pick balanced split near midpoint, preferring punctuation breaks (comma/semicolon/dash/colon)
            m = len(sub)
            best_k = max(1, m // 2)
            best_cost = 10**9
            for k in range(1, m):
                left_s = " ".join(sub[:k])
                right_s = " ".join(sub[k:])
                balance = abs(len(left_s) - len(right_s))
                punct_bonus = -14 if sub[k - 1].endswith((",", ";", ":", "—", "–", "-")) else 0
                short_pen = 22 if (k < 2 or m - k < 2) else 0
                cost = balance + punct_bonus + short_pen
                if cost < best_cost:
                    best_cost = cost
                    best_k = k
            return _split_long_span(toks, lo, lo + best_k) + _split_long_span(toks, lo + best_k, hi)

        def _build_windows(toks: list[str]) -> list[tuple[int, int]]:
            if not toks:
                return []
            # 1. Split on sentence-ending punctuation (. ! ? …)
            sents: list[tuple[int, int]] = []
            st = 0
            for ti, tk in enumerate(toks):
                if tk.endswith((".", "!", "?", "…")) or (
                    len(tk) >= 2 and tk[-1] in ('"', "»", ")", "'") and tk[-2] in (".", "!", "?", "…")
                ):
                    sents.append((st, ti + 1))
                    st = ti + 1
            if st < len(toks):
                sents.append((st, len(toks)))
            # Merge tiny trailing 1-2 word fragments if combined stays compact
            merged: list[tuple[int, int]] = []
            for a, b in sents:
                if merged and (b - a) <= 2:
                    pa, pb = merged[-1]
                    if (b - pa) <= max_words and len(" ".join(toks[pa:b])) <= max_chars:
                        merged[-1] = (pa, b)
                        continue
                merged.append((a, b))
            # 2. Split any sentence exceeding max_words / max_chars cleanly
            wins: list[tuple[int, int]] = []
            for a, b in merged:
                wins.extend(_split_long_span(toks, a, b))
            return wins or [(0, len(toks))]

        def _match_span(tok_norms: list[str], w_parts: list[str], cursor: int) -> tuple[int, int]:
            m = len(tok_norms)
            k = len(w_parts)
            if m == 0 or k == 0:
                return (0, 0)
            c0 = cursor if cursor < m else 0
            # Pass 1: exact contiguous match starting from c0 (near window first, then rest of line)
            for pos in range(c0, max(c0, m - k + 1)):
                if all(tok_norms[pos + j] == w_parts[j] for j in range(k)):
                    return (pos, pos + k)
            # Pass 2: prefix / stem / near-form match within a short lookahead window
            look_hi = min(m - k + 1, c0 + max(6, k + 3))
            for pos in range(c0, max(c0, look_hi)):
                ok_near = True
                for j in range(k):
                    tn, wn = tok_norms[pos + j], w_parts[j]
                    if tn == wn:
                        continue
                    if len(tn) >= 3 and len(wn) >= 3 and (tn[:3] == wn[:3] or tn in wn or wn in tn):
                        continue
                    if len(tn) >= 3 and len(wn) >= 3 and _dl.SequenceMatcher(None, tn, wn).ratio() >= 0.65:
                        continue
                    ok_near = False
                    break
                if ok_near:
                    return (pos, pos + k)
            # Pass 3: exact match earlier in line (e.g. repeated chorus / cursor wrap)
            for pos in range(0, min(c0, max(0, m - k + 1))):
                if all(tok_norms[pos + j] == w_parts[j] for j in range(k)):
                    return (pos, pos + k)
            # Pass 4: graceful cursor fallback so progress still advances cleanly
            s_fb = min(c0, max(0, m - 1))
            return (s_fb, min(m, s_fb + k))

        for (ln_s, _spk_s), idxs in runs:
            if ln_s:
                toks = ln_s.split()
            else:
                toks = " ".join(str(clips[i].get("word") or "").strip() for i in idxs).split()
            if not toks:
                continue
            tok_norms = [cls._tok_norm(t) for t in toks]
            windows = _build_windows(toks)
            cursor = 0
            for ci in idxs:
                wd_raw = str(clips[ci].get("word") or "").strip()
                w_parts = [cls._tok_norm(p) for p in wd_raw.split() if cls._tok_norm(p)]
                if not w_parts:
                    # Find window holding current cursor
                    w0, w1 = next(((a, b) for a, b in windows if a <= min(cursor, len(toks) - 1) < b), windows[0])
                    result[ci] = (" ".join(toks[w0:w1]), (0, 0))
                    continue
                s, e = _match_span(tok_norms, w_parts, cursor)
                cursor = e
                # Find window containing `s`
                win_idx = next((wi for wi, (a, b) in enumerate(windows) if a <= s < b), len(windows) - 1)
                w0, w1 = windows[win_idx]
                if e <= w1:
                    result[ci] = (" ".join(toks[w0:w1]), (s - w0, e - w0))
                else:
                    # Phrase clip spans across a sentence/window break (e.g. `"жизни Я"` across `"жизни. Я"`):
                    # build a clean bridge window from `s` into the next window so BOTH spoken words highlight!
                    nxt_end = windows[win_idx + 1][1] if (win_idx + 1) < len(windows) else len(toks)
                    b_end = max(e, min(nxt_end, s + max_words))
                    result[ci] = (" ".join(toks[s:b_end]), (0, e - s))
        return result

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
        active_range: Optional[tuple[int, int]] = None,
    ) -> Any:
        """Render a transparent overlay keeping >=84% of the original video fully visible:
        compact top-left translucent source badge (`#03/16 · Видео… · 12:34`) with timestamp never clipped
        + clean windowed 1-or-2-line bottom karaoke strip highlighting the exact spoken word/phrase in gold
        with left-to-right progress (spoken=bright white, active=gold pill, upcoming=soft gray)."""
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

        # 2. Bottom karaoke lyric strip: clean 1-or-2 line layout, NEVER clipped off-screen
        ln_txt = str(line or "").strip()
        wd_txt = str(word or "").strip()
        if show_lyric and (ln_txt or wd_txt):
            display_line = ln_txt or wd_txt
            toks = display_line.split()
            if not toks:
                return canvas

            # Resolve exact active span `[a0, a1)` (supports both pre-planned span & direct multi-word callers)
            a0, a1 = 0, 0
            if active_range is not None:
                r0, r1 = int(active_range[0]), int(active_range[1])
                r0 = max(0, min(len(toks), r0))
                r1 = max(r0, min(len(toks), r1))
                a0, a1 = r0, r1
            elif wd_txt:
                tok_norms = [self._tok_norm(t) for t in toks]
                w_parts = [self._tok_norm(p) for p in wd_txt.split() if self._tok_norm(p)]
                k = len(w_parts)
                if k > 0:
                    for pos in range(max(0, len(toks) - k + 1)):
                        if all(tok_norms[pos + j] == w_parts[j] for j in range(k)):
                            a0, a1 = pos, pos + k
                            break
                    if a0 == a1 and k == 1:
                        for pos, tn in enumerate(tok_norms):
                            if w_parts[0] and w_parts[0] in tn:
                                a0, a1 = pos, pos + 1
                                break

            def _font_for(sz: int) -> Any:
                return _PILFont.truetype(fp_bold, sz) if fp_bold else _PILFont.load_default()

            def _measure_row(row_toks: list[str], fnt: Any, sw_i: int) -> tuple[list[int], int, int]:
                if hasattr(draw, "textlength"):
                    sp = max(4, int(round(draw.textlength(" ", font=fnt))))
                    wds = [max(4, int(round(draw.textlength(t, font=fnt)))) for t in row_toks]
                else:
                    sp = max(4, draw.textbbox((0, 0), " ", font=fnt)[2])
                    wds = [max(4, draw.textbbox((0, 0), t, font=fnt, stroke_width=sw_i)[2]) for t in row_toks]
                return wds, sp, sum(wds) + sp * max(0, len(row_toks) - 1)

            max_w = int(width * 0.90)
            fs_base = max(20, min(44, int(min(width * 0.048, height * 0.056))))
            min_1line = max(22, int(fs_base * 0.78))
            fs_l = fs_base
            f_l = _font_for(fs_l)
            sw = max(2, fs_l // 12)
            rows_idx: list[list[int]] = [list(range(len(toks)))]

            # Try fitting cleanly on 1 line down to min_1line; otherwise wrap into 2 balanced centered lines
            fits_one = False
            cur_fs = fs_base
            while cur_fs >= min_1line:
                cf = _font_for(cur_fs)
                csw = max(2, cur_fs // 12)
                _, _, tot_w = _measure_row(toks, cf, csw)
                if tot_w <= max_w:
                    fs_l, f_l, sw = cur_fs, cf, csw
                    fits_one = True
                    break
                cur_fs -= 2

            if not fits_one and len(toks) >= 2:
                fs_l = max(18, int(fs_base * 0.92))
                f_l = _font_for(fs_l)
                sw = max(2, fs_l // 12)
                best_split = max(1, len(toks) // 2)
                best_score = 10**9
                for k in range(1, len(toks)):
                    _, _, w1 = _measure_row(toks[:k], f_l, sw)
                    _, _, w2 = _measure_row(toks[k:], f_l, sw)
                    sc = max(w1, w2) + abs(w1 - w2) // 4
                    if toks[k - 1].endswith((",", ";", ":", "—", "–", ".", "!", "?")):
                        sc -= int(max_w * 0.06)
                    if sc < best_score:
                        best_score = sc
                        best_split = k
                rows_idx = [list(range(0, best_split)), list(range(best_split, len(toks)))]
                while fs_l > 16:
                    f_l = _font_for(fs_l)
                    sw = max(2, fs_l // 12)
                    _, _, w1 = _measure_row([toks[i] for i in rows_idx[0]], f_l, sw)
                    _, _, w2 = _measure_row([toks[i] for i in rows_idx[1]], f_l, sw)
                    if max(w1, w2) <= max_w:
                        break
                    fs_l -= 2
            elif not fits_one:
                while fs_l > 16:
                    f_l = _font_for(fs_l)
                    sw = max(2, fs_l // 12)
                    _, _, tot_w = _measure_row(toks, f_l, sw)
                    if tot_w <= max_w:
                        break
                    fs_l -= 2

            ref_bb = draw.textbbox((0, 0), "ЙйДдЩщ", font=f_l, stroke_width=sw)
            line_h = max(12, ref_bb[3] - ref_bb[1])
            top_off = ref_bb[1]
            row_gap = max(10, int(fs_l * 0.34))
            n_rows = len(rows_idx)
            content_h = n_rows * line_h + max(0, n_rows - 1) * row_gap
            pad_v = max(16, int(fs_l * 0.48))
            bar_h = max(62 if n_rows == 1 else 96, content_h + pad_v * 2)
            bar_top = height - bar_h
            draw.rectangle([0, bar_top, width, height], fill=(8, 10, 16, 188))
            draw.line([(0, bar_top), (width, bar_top)], fill=(255, 208, 70, 155), width=2)

            has_active = a1 > a0
            y_cursor = bar_top + (bar_h - content_h) // 2
            for r_ids in rows_idx:
                r_toks = [toks[i] for i in r_ids]
                tok_widths, sp_w, row_w = _measure_row(r_toks, f_l, sw)
                cx = max(16, (width - row_w) // 2)
                xs: list[tuple[int, int, int]] = []
                for ti, tw_i in zip(r_ids, tok_widths):
                    xs.append((ti, cx, cx + tw_i))
                    cx += tw_i + sp_w

                # Draw ONE unified warm gold pill across the contiguous active phrase on this row
                if has_active:
                    act_xs = [(x0_i, x1_i) for ti, x0_i, x1_i in xs if a0 <= ti < a1]
                    if act_xs:
                        px0 = act_xs[0][0] - 6
                        px1 = act_xs[-1][1] + 6
                        draw.rounded_rectangle(
                            [px0, y_cursor - 5, px1, y_cursor + line_h + 6],
                            radius=10,
                            fill=(255, 196, 40, 66),
                            outline=(255, 214, 80, 150),
                            width=1,
                        )

                y_draw = y_cursor - top_off
                for ti, x0_i, _x1_i in xs:
                    if not has_active:
                        fill_c = (242, 246, 255, 240)
                    elif a0 <= ti < a1:
                        fill_c = (255, 226, 72, 255)
                    elif ti < a0:
                        fill_c = (245, 248, 255, 245)
                    else:
                        fill_c = (182, 190, 208, 172)
                    draw.text(
                        (x0_i, y_draw),
                        toks[ti],
                        font=f_l,
                        fill=fill_c,
                        stroke_width=sw,
                        stroke_fill=(6, 6, 12, 245),
                    )
                y_cursor += line_h + row_gap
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
        cut_flash: bool = False,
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
        - `word_gap` (default 0.10s, Embro 08.12: words must not sound abrupt): natural breathing space after each cut word (holds final video frame
          cleanly while letting the backing melody breathe). Overridable per clip via `pause_after`.
        - `phrase_pause` (default 0.30s): automatic musical phrase pause whenever `line` changes between clips.
        - `crossfade_ms` (default 40ms): true overlapping audio `acrossfade` across adjacent word cuts so
          audio transitions glide smoothly without clicks or jarring hard cuts!
        - `cut_flash` (default False, Embro 08.12): no jarring white flash strobe between cuts unless explicitly enabled.
        - `audio_glue` (default True): cohesive vocal bus EQ + subtle room glue + dynamic leveling across
          the joined vocal track BEFORE gentle sidechain-ducking of the instrumental backing track."""
        import numpy as _np
        import wave as _wave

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
        karaoke_plan = self._plan_karaoke_windows(used_clips)

        with tempfile.TemporaryDirectory(prefix="mashup_") as td:
            td_p = Path(td)
            v_segs: list[Path] = []
            seg_meta: list[dict[str, Any]] = []
            seg_durs: list[float] = []
            seg_gaps: list[float] = []

            # Pass 1: extract & overlap-add audio segments first to lock exact sample-accurate clip boundaries
            # (eliminates cumulative 30fps floor-rounding A/V drift & prevents -shortest from chopping the final word!)
            bus = _np.zeros((0, 2), dtype=_np.float32)
            clip_start_samples: list[int] = []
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

                total_seg_a = spoken_dur + gap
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

                aseg_p = td_p / f"aseg_{idx:02d}.wav"
                cmd_a: list[str] = []
                if s0 > 0.01:
                    cmd_a += ["-ss", f"{s0:.3f}"]
                cmd_a += [
                    "-t", f"{raw_dur:.3f}", "-i", str(s_p),
                    "-vn", "-filter_complex", a_chain,
                    "-map", "[aout]", "-c:a", "pcm_s16le", "-ar", "44100", "-ac", "2", str(aseg_p),
                ]
                rr_a = self.ffmpeg_run(cmd_a, timeout=60)
                if not rr_a["ok"]:
                    return {"ok": False, "error": f"Сбой аудио клипа #{idx + 1}: {rr_a.get('stderr_tail', '')[:220]}"}

                seg = self._decode_f32(aseg_p, 44100, 2)
                if getattr(seg, "size", 0) == 0:
                    seg = _np.zeros((max(1, int(round(total_seg_a * 44100))), 2), dtype=_np.float32)
                else:
                    seg = seg.astype(_np.float32)

                if idx == 0 or bus.shape[0] == 0:
                    clip_start_samples.append(0)
                    bus = seg
                elif xf_sec >= 0.008:
                    # Overlap-add in numpy: a chain of ffmpeg acrossfade over short word segments drops most of them
                    # (07.12, ffmpeg 7.0/7.1: 9 segments of 4.6 s came out 1.2-1.9 s — the «каша» in word mashups).
                    eff_xf = min(xf_sec, max(0.008, min(seg_durs[-1], total_seg_a) * 0.25))
                    k = min(int(eff_xf * 44100), bus.shape[0], seg.shape[0])
                    if k > 1:
                        clip_start_samples.append(bus.shape[0] - k)
                        ramp = _np.sin(_np.linspace(0, _np.pi / 2, k, dtype=_np.float32))[:, None]
                        bus[-k:] = bus[-k:] * ramp[::-1] + seg[:k] * ramp
                        bus = _np.concatenate([bus, seg[k:]])
                    else:
                        clip_start_samples.append(bus.shape[0])
                        bus = _np.concatenate([bus, seg])
                else:
                    clip_start_samples.append(bus.shape[0])
                    bus = _np.concatenate([bus, seg])

                seg_durs.append(total_seg_a)
                seg_gaps.append(gap)
                seg_meta.append({
                    "src": s_p,
                    "s0": s0,
                    "raw_dur": raw_dur,
                    "speed": speed,
                    "spoken_dur": spoken_dur,
                    "cl": cl,
                })

            aud_bus_dur = bus.shape[0] / 44100.0
            last_spoken_end = (clip_start_samples[-1] / 44100.0) + seg_meta[-1]["spoken_dur"]
            # Exact visual cut endpoints locked to sample timeline; last clip extends +0.18s past audio
            # so -shortest NEVER cuts the final spoken word!
            slot_ends = [
                (clip_start_samples[i + 1] / 44100.0) if (i + 1) < n_total else (aud_bus_dur + 0.18)
                for i in range(n_total)
            ]

            joined_raw = td_p / "mashup_joined_raw.wav"
            with _wave.open(str(joined_raw), "wb") as wf:
                wf.setnchannels(2)
                wf.setsampwidth(2)
                wf.setframerate(44100)
                wf.writeframes((_np.clip(bus, -1, 1) * 32767).astype("<i2").tobytes())

            aud_joined = td_p / "mashup_vocals.wav"
            a_fc = "[0:a]aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo[vbus]"
            if audio_glue:
                # Unified studio vocal bus: gentle tonal match + soft room cohesion + smooth leveling
                a_fc += ";[vbus]highpass=f=85,lowpass=f=9500,aecho=0.84:0.88:26:0.14,dynaudnorm=f=120:g=7:p=0.90:m=10[aout]"
            else:
                a_fc += ";[vbus]dynaudnorm=f=120:g=7:p=0.90:m=10[aout]"
            rc_a = self.ffmpeg_run(
                ["-i", str(joined_raw), "-filter_complex", a_fc, "-map", "[aout]",
                 "-c:a", "pcm_s16le", "-ar", "44100", "-ac", "2", str(aud_joined)],
                timeout=90,
            )
            if not rc_a["ok"]:
                return {**rc_a, "error": f"Ошибка сглаживания аудио мешапа: {rc_a.get('stderr_tail', '')[:220]}"}

            # Pass 2: render video segments with exact cumulative frame accounting (<= ±0.5 frame error over 48 clips!)
            cum_v_frames = 0
            for idx, sm in enumerate(seg_meta):
                cl = sm["cl"]
                s_p = sm["src"]
                s0 = sm["s0"]
                raw_dur = sm["raw_dur"]
                speed = sm["speed"]
                target_cum_frames = max(cum_v_frames + 2, int(round(slot_ends[idx] * f)))
                seg_frames = target_cum_frames - cum_v_frames
                cum_v_frames = target_cum_frames
                seg_v_dur = seg_frames / float(f)

                ov_p = td_p / f"ov_{idx:02d}.png"
                has_ov = bool(show_source_badge or show_lyric)
                if has_ov:
                    win_line, act_rng = karaoke_plan[idx] if idx < len(karaoke_plan) else (str(cl.get("line") or ""), None)
                    ov_img = self._render_mashup_overlay_rgba(
                        w, h,
                        word=str(cl.get("word") or ""),
                        line=win_line or str(cl.get("line") or ""),
                        source_label=str(cl.get("source_label") or s_p.stem),
                        clip_num=idx + 1,
                        total_clips=n_total,
                        show_source_badge=show_source_badge,
                        show_lyric=show_lyric,
                        active_range=act_rng,
                    )
                    ov_img.save(ov_p)

                v_chain = (
                    f"[0:v]setpts=(PTS-STARTPTS)/{speed:.4f},fps={f},"
                    f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},setsar=1,"
                    f"tpad=stop_mode=clone:stop_duration={seg_v_dur + 1.0:.3f}"
                )
                if cut_flash:
                    v_chain += ",eq=brightness=0.11:enable='lt(t,0.05)'"
                if has_ov:
                    v_chain += "[base];[base][1:v]overlay=0:0:format=auto,setpts=PTS-STARTPTS,format=yuv420p[vout]"
                else:
                    v_chain += ",setpts=PTS-STARTPTS,format=yuv420p[vout]"

                vseg_p = td_p / f"vseg_{idx:02d}.mp4"
                cmd_v: list[str] = []
                if s0 > 0.01:
                    cmd_v += ["-ss", f"{s0:.3f}"]
                cmd_v += ["-t", f"{raw_dur:.3f}", "-i", str(s_p)]
                if has_ov:
                    cmd_v += ["-i", str(ov_p)]
                cmd_v += [
                    "-filter_complex", v_chain,
                    "-map", "[vout]", "-an", "-frames:v", str(seg_frames),
                    "-r", str(f), "-video_track_timescale", str(f * 1000),
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
                    "-threads", "2", str(vseg_p),
                ]
                rr_v = self.ffmpeg_run(cmd_v, timeout=60)
                if not rr_v["ok"]:
                    return {"ok": False, "error": f"Сбой рендера клипа #{idx + 1}: {rr_v.get('stderr_tail', '')[:220]}"}
                v_segs.append(vseg_p)

            # 1. Lossless video concat (exact CFR MP4 segments prevent Matroska 1-frame-per-cut A/V drift!)
            list_p = td_p / "vconcat.txt"
            list_p.write_text("\n".join(f"file '{sp}'" for sp in v_segs), encoding="utf-8")
            vid_only = td_p / "mashup_video.mp4"
            rc_v = self.ffmpeg_run(["-f", "concat", "-safe", "0", "-i", str(list_p), "-c:v", "copy", str(vid_only)], timeout=90)
            if not rc_v["ok"]:
                return {**rc_v, "error": f"Ошибка склейки видео мешапа: {rc_v.get('stderr_tail', '')[:220]}"}

            v_info = self.probe_media(vid_only)
            a_info = self.probe_media(aud_joined)
            total_dur = max(0.5, float(v_info.get("duration") or sum(seg_durs)))
            aud_dur = max(0.5, float(a_info.get("duration") or total_dur))
            fo = max(0.0, min(seg_gaps[-1] if seg_gaps else 0.0, float(fade_out or 0.0)))
            fade_ref_dur = total_dur if bg_p is not None else min(total_dur, aud_dur)
            fo_st = max(last_spoken_end + 0.03, fade_ref_dur - fo)
            fo_eff = max(0.0, fade_ref_dur - fo_st)
            afade_s = f",afade=t=out:st={fo_st:.3f}:d={fo_eff:.3f}" if fo_eff >= 0.08 else ""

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
        cj_str = self._save_clips_sidecar(d_p, used_clips)
        return {
            "ok": True,
            "path": str(d_p),
            "clips_json": cj_str,
            "clips_count": len(v_segs),
            "word_gap": def_gap,
            "phrase_pause": phr_gap,
            "crossfade_ms": round(xf_sec * 1000.0, 1),
            "elapsed_sec": round(time.monotonic() - t0, 2),
            "preflight": qa,
            "info": qa.get("info") or self.probe_media(d_p),
        }

    def _save_clips_sidecar(self, dst_path: Path, clips_list: list[dict[str, Any]]) -> str:
        """Auto-save `<dst_stem>_clips.json` beside every rendered mashup so follow-up edit turns
        (even after video_director / manual python_repl builds) always know exact clips & spoken words."""
        import json as _js

        try:
            ws_root = self._ws_resolve(".")
            cj_p = dst_path.with_name(f"{dst_path.stem}_clips.json")
            clean_clips: list[dict[str, Any]] = []
            for cl in clips_list:
                if not isinstance(cl, dict):
                    continue
                item = dict(cl)
                src_val = item.get("src")
                if src_val is not None:
                    sp = self._ws_resolve(src_val)
                    try:
                        rel = sp.resolve().relative_to(ws_root.resolve())
                        item["src"] = f"/workspace/{rel.as_posix()}"
                    except Exception:
                        item["src"] = str(src_val)
                clean_clips.append(item)
            cj_p.write_text(_js.dumps(clean_clips, ensure_ascii=False, indent=2), encoding="utf-8")
            try:
                rel_cj = cj_p.resolve().relative_to(ws_root.resolve())
                return f"/workspace/{rel_cj.as_posix()}"
            except Exception:
                return str(cj_p)
        except Exception:
            return ""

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

        with tempfile.TemporaryDirectory(prefix="mvoice_") as td, ExitStack() as cleanup:
            td_p = Path(td)
            placed: list[tuple[Any, float, float, dict[str, Any]]] = []
            cursor = 0.0

            requests = []
            batch_id = uuid.uuid4().hex[:12]
            for idx, raw in enumerate(lines[:24]):
                item = raw if isinstance(raw, dict) else {}
                filename = f"tmp_mv_{batch_id}_{idx:02d}.ogg"
                cleanup.callback(self._ws_resolve(filename).unlink, missing_ok=True)
                requests.append(dict(
                    text=str(item.get("text") or "").strip(), filename=filename,
                    voice_id=str(item.get("voice_id") or item.get("voice") or item.get("speaker") or item.get("name") or ""),
                    **{key: str(item.get(key) or "") for key in ("style", "scene", "pace", "accent")},
                ))
            batch = self.tts_to_files(requests, concurrency=4, workspace_only=True)
            results = batch["results"]
            counts = dict(total_lines=len(lines), synthesized_lines=batch["succeeded"],
                          truncated_lines=len(lines) - len(requests))
            if not batch["ok"] or len(results) != len(requests):
                return dict(counts, ok=False, error="line_synthesis_failed", results=results)
            for idx, res_tts in enumerate(results):
                item = lines[idx]
                txt = requests[idx]["text"]
                spk = str(item.get("speaker") or item.get("name") or f"Speaker{idx + 1}").strip()
                vid = requests[idx]["voice_id"]
                src_p = self._ws_resolve(res_tts["path"])
                raw_wav = td_p / f"line_{idx:02d}.wav"
                rr_dec = self.ffmpeg_run(
                    ["-i", str(src_p), "-vn", "-ar", str(sr), "-ac", "2", "-c:a", "pcm_s16le", str(raw_wav)],
                    timeout=30,
                )
                if not rr_dec["ok"] or not raw_wav.is_file():
                    return dict(counts, ok=False, error="line_decode_failed", index=idx, results=results)

                with _wave.open(str(raw_wav), "rb") as wf:
                    raw_bytes = wf.readframes(wf.getnframes())
                pcm = np.frombuffer(raw_bytes, dtype=np.int16).astype(np.float32).reshape(-1, 2) / 32768.0
                if pcm.shape[0] < int(sr * 0.05):
                    return dict(counts, ok=False, error="short_clip", index=idx, results=results)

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
                    "voice_id": str(res_tts.get("resolved_voice_id") or res_tts.get("voice") or vid),
                    "provider": res_tts.get("provider"),
                    "sha256": res_tts.get("sha256"),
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
            **counts,
            "lines_count": len(placed),
            "duration": round(float(info_out.get("duration") or total_dur), 2),
            "elapsed_sec": round(time.monotonic() - t0, 2),
            "timeline": [meta for _, _, _, meta in placed],
            "info": info_out,
        }

    @staticmethod
    def _note_to_hz(note: str) -> Optional[float]:
        """Parse scientific pitch notation (e.g. 'C4', 'A#3', 'Bb4', 'F#5') -> Hz (A4 = 440.0)."""
        m = re.fullmatch(r"\s*([A-Ga-g])([#b♯♭]?)(-?\d)\s*", str(note or ""))
        if not m:
            return None
        base_map = {"c": 0, "d": 2, "e": 4, "f": 5, "g": 7, "a": 9, "b": 11}
        semi = base_map[m.group(1).lower()]
        acc = m.group(2)
        if acc in ("#", "♯"):
            semi += 1
        elif acc in ("b", "♭"):
            semi -= 1
        octave = int(m.group(3))
        midi = (octave + 1) * 12 + semi
        return 440.0 * (2.0 ** ((midi - 69) / 12.0))

    def build_audio_pack(
        self,
        items: Optional[list[dict[str, Any]]] = None,
        out_dir: str = "/workspace/audio_pack",
        *,
        base_audio: Any = "",
        notes: Optional[list[Any]] = None,
        format: str = "mp3",
        normalize: bool = True,
        demo_path: str = "",
    ) -> dict[str, Any]:
        """Build a clean, normalized pack of up to 24 individual audio tracks (ready for Telegram inline
        Audio Playlists via `send_album(paths, titles=...)` or optional stitched `demo_path`).

        Two studio modes:
        - Mode A (`items`): parallel Fish Audio TTS batch (`[{text, voice_id, title, style, pace, accent, filename, performer}]`)
          -> silence trim, -16 dBFS RMS normalization, 12ms cosine fade, MP3/OGG/M4A/WAV encoding with ID3 tags.
        - Mode B (`base_audio` + `notes`): pitch-shift a base voice/sample across musical notes (`['C4','D4','E4',...]`)
          or semitone offsets (`[0, 2, 4, 5, 7]`) using YIN base-pitch estimation + FFmpeg rubberband/asetrate fallback.
        """
        import math as _math
        import numpy as np
        import wave as _wave

        t0 = time.monotonic()
        sr = 48000
        fmt = str(format or "mp3").strip().lower().lstrip(".")
        if fmt not in ("mp3", "wav", "ogg", "m4a"):
            fmt = "mp3"
        codec_map = {
            "mp3": ["-c:a", "libmp3lame", "-b:a", "192k"],
            "m4a": ["-c:a", "aac", "-b:a", "192k"],
            "ogg": ["-c:a", "libopus", "-b:a", "96k"],
            "wav": ["-c:a", "pcm_s16le"],
        }
        codec_args = codec_map[fmt]

        try:
            od_res, ws_out_dir = self._safe_ws_file(out_dir or "/workspace/audio_pack")
        except ValueError as ve:
            return {"ok": False, "error": str(ve)}
        ws_root = self._workspace_dir().resolve()
        if not (od_res == ws_root or od_res.is_relative_to(ws_root)):
            return {"ok": False, "error": f"out_dir escapes workspace: {out_dir}"}
        od_res.mkdir(parents=True, exist_ok=True)

        def _safe_stem(raw: str, fallback: str) -> str:
            cleaned = re.sub(r"[^0-9A-Za-zА-Яа-яЁё_#-]+", "_", str(raw or "").strip()).strip("_")[:48]
            return cleaned or fallback

        def _polish_pcm(wav_in: Path) -> Optional[Any]:
            if not wav_in.is_file():
                return None
            with _wave.open(str(wav_in), "rb") as wf:
                raw_b = wf.readframes(wf.getnframes())
                nch = wf.getnchannels()
            pcm_raw = np.frombuffer(raw_b, dtype=np.int16).astype(np.float32) / 32768.0
            if nch == 1:
                pcm = np.stack([pcm_raw, pcm_raw], axis=1)
            else:
                pcm = pcm_raw.reshape(-1, nch)[:, :2]
            if pcm.shape[0] < int(sr * 0.04):
                return None
            env = np.max(np.abs(pcm), axis=1)
            nz = np.flatnonzero(env > 0.004)
            if nz.size > 0:
                pad_n = int(sr * 0.025)
                i0 = max(0, int(nz[0]) - pad_n)
                i1 = min(pcm.shape[0], int(nz[-1]) + pad_n)
                pcm = pcm[i0:i1].copy()
            if normalize and pcm.shape[0] > 0:
                rms = float(np.sqrt(np.mean(pcm * pcm)))
                if rms > 1e-4:
                    gain = min(3.2, max(0.35, 0.16 / rms))
                    pcm = pcm * gain
                peak = float(np.max(np.abs(pcm)))
                if peak > 0.90:
                    pcm = pcm * (0.90 / peak)
            fade_n = min(int(sr * 0.012), pcm.shape[0] // 4)
            if fade_n > 2:
                ramp = 0.5 * (1.0 - np.cos(np.linspace(0.0, np.pi, fade_n, dtype=np.float32)))[:, None]
                pcm[:fade_n] *= ramp
                pcm[-fade_n:] *= ramp[::-1]
            return pcm

        def _encode_pcm(pcm: Any, dest: Path, td_p: Path, tag: str, title: str, performer: str) -> bool:
            tmp_w = td_p / f"pol_{tag}.wav"
            out_i16 = np.clip(np.round(pcm * 32767.0), -32768, 32767).astype(np.int16)
            with _wave.open(str(tmp_w), "wb") as wf:
                wf.setnchannels(2)
                wf.setsampwidth(2)
                wf.setframerate(sr)
                wf.writeframes(out_i16.tobytes())
            cmd = ["-i", str(tmp_w), *codec_args, "-ar", str(sr), "-ac", "2"]
            if title:
                cmd += ["-metadata", f"title={title[:96]}"]
            if performer:
                cmd += ["-metadata", f"artist={performer[:64]}"]
            cmd.append(str(dest))
            rr = self.ffmpeg_run(cmd, timeout=45)
            return bool(rr.get("ok") and dest.is_file() and dest.stat().st_size > 100)

        out_paths: list[str] = []
        out_titles: list[str] = []
        polished_pcms: list[Any] = []
        errors: list[dict[str, Any]] = []
        mode = ""

        with tempfile.TemporaryDirectory(prefix="apack_") as td, ExitStack() as cleanup:
            td_p = Path(td)
            if items:
                mode = "tts_items"
                used_items = [x for x in list(items)[:24] if isinstance(x, dict) and str(x.get("text") or "").strip()]
                if not used_items:
                    return {"ok": False, "error": "empty_items"}
                batch_id = uuid.uuid4().hex[:10]
                requests = []
                for idx, it in enumerate(used_items):
                    tmp_name = f"tmp_ap_{batch_id}_{idx:02d}.ogg"
                    cleanup.callback(self._ws_resolve(tmp_name).unlink, missing_ok=True)
                    requests.append(dict(
                        text=str(it.get("text") or "").strip(),
                        filename=tmp_name,
                        voice_id=str(it.get("voice_id") or it.get("voice") or it.get("speaker") or ""),
                        **{k: str(it.get(k) or "") for k in ("style", "scene", "pace", "accent")},
                    ))
                batch = self.tts_to_files(requests, concurrency=4, workspace_only=True)
                results = batch.get("results") or []
                for idx, (it, res_t) in enumerate(zip(used_items, results)):
                    title = str(it.get("title") or it.get("label") or it.get("text") or f"Track {idx + 1}").strip()[:80]
                    performer = str(it.get("performer") or it.get("speaker") or it.get("voice_id") or "").strip()[:64]
                    if not isinstance(res_t, dict) or not res_t.get("ok") or not res_t.get("path"):
                        errors.append({"index": idx, "title": title, "error": str((res_t or {}).get("error") or "tts_failed")})
                        continue
                    try:
                        src_p, _ = self._safe_ws_file(res_t["path"])
                    except ValueError:
                        src_p = self._ws_resolve(res_t["path"])
                    dec_w = td_p / f"dec_{idx:02d}.wav"
                    rr_d = self.ffmpeg_run(["-i", str(src_p), "-vn", "-ar", str(sr), "-ac", "2", "-c:a", "pcm_s16le", str(dec_w)], timeout=30)
                    pcm = _polish_pcm(dec_w) if rr_d.get("ok") else None
                    if pcm is None:
                        errors.append({"index": idx, "title": title, "error": "decode_or_empty"})
                        continue
                    raw_fn = str(it.get("filename") or "").strip()
                    stem = _safe_stem(Path(raw_fn).stem if raw_fn else title, f"track_{idx + 1:02d}")
                    dest = od_res / f"{idx + 1:02d}_{stem}.{fmt}"
                    if _encode_pcm(pcm, dest, td_p, f"{idx:02d}", title, performer):
                        out_paths.append(f"/workspace/{dest.relative_to(ws_root).as_posix()}")
                        out_titles.append(title)
                        polished_pcms.append(pcm)
                    else:
                        errors.append({"index": idx, "title": title, "error": "encode_failed"})

            elif str(base_audio or "").strip() and notes:
                mode = "pitch_notes"
                try:
                    base_p, _ = self._safe_ws_file(base_audio)
                except ValueError as ve:
                    return {"ok": False, "error": str(ve)}
                if not base_p.is_file():
                    return {"ok": False, "error": f"base_audio not found: {base_audio}"}
                base_st = self._audio_stats_one(base_p, pitch=True)
                base_hz = float(((base_st.get("pitch") or {}).get("median_hz")) or 0.0)
                if base_hz < 50.0 or base_hz > 2000.0:
                    base_hz = 261.6256  # C4 fallback for unvoiced/percussive base samples
                used_notes = list(notes)[:24]
                for idx, nspec in enumerate(used_notes):
                    if isinstance(nspec, (int, float)):
                        semi = max(-24.0, min(24.0, float(nspec)))
                        title = f"{base_p.stem} ({semi:+g}st)"
                        fname_part = f"{semi:+g}st"
                    else:
                        n_str = str(nspec or "").strip()
                        tgt_hz = self._note_to_hz(n_str)
                        if tgt_hz is not None:
                            semi = max(-24.0, min(24.0, 12.0 * _math.log2(tgt_hz / base_hz)))
                            title = n_str.upper()
                            fname_part = n_str.upper()
                        else:
                            try:
                                semi = max(-24.0, min(24.0, float(n_str)))
                            except ValueError:
                                errors.append({"index": idx, "note": n_str, "error": "invalid_note"})
                                continue
                            title = f"{base_p.stem} ({semi:+g}st)"
                            fname_part = f"{semi:+g}st"
                    factor = 2.0 ** (semi / 12.0)
                    shifted_w = td_p / f"sh_{idx:02d}.wav"
                    if abs(semi) < 0.05:
                        rr_s = self.ffmpeg_run(["-i", str(base_p), "-vn", "-ar", str(sr), "-ac", "2", "-c:a", "pcm_s16le", str(shifted_w)], timeout=30)
                    else:
                        rr_s = self.ffmpeg_run(
                            ["-i", str(base_p), "-vn", "-af", f"rubberband=pitch={factor:.6f}:tempo=1.0:formant=preserved",
                             "-ar", str(sr), "-ac", "2", "-c:a", "pcm_s16le", str(shifted_w)],
                            timeout=30,
                        )
                        if not rr_s.get("ok") or not shifted_w.is_file():
                            # Clean fallback without librubberband: asetrate + aresample + chained atempo
                            f_steps = [f"asetrate={max(4000, int(round(sr * factor)))}", f"aresample={sr}"]
                            rem_t = 1.0 / factor
                            while rem_t < 0.5:
                                f_steps.append("atempo=0.5")
                                rem_t /= 0.5
                            while rem_t > 2.0:
                                f_steps.append("atempo=2.0")
                                rem_t /= 2.0
                            if abs(rem_t - 1.0) > 0.01:
                                f_steps.append(f"atempo={rem_t:.5f}")
                            rr_s = self.ffmpeg_run(
                                ["-i", str(base_p), "-vn", "-af", ",".join(f_steps),
                                 "-ar", str(sr), "-ac", "2", "-c:a", "pcm_s16le", str(shifted_w)],
                                timeout=30,
                            )
                    pcm = _polish_pcm(shifted_w) if rr_s.get("ok") else None
                    if pcm is None:
                        errors.append({"index": idx, "title": title, "error": "pitch_shift_failed"})
                        continue
                    stem = _safe_stem(fname_part, f"note_{idx + 1:02d}")
                    dest = od_res / f"{idx + 1:02d}_{stem}.{fmt}"
                    if _encode_pcm(pcm, dest, td_p, f"n{idx:02d}", title, base_p.stem):
                        out_paths.append(f"/workspace/{dest.relative_to(ws_root).as_posix()}")
                        out_titles.append(title)
                        polished_pcms.append(pcm)
                    else:
                        errors.append({"index": idx, "title": title, "error": "encode_failed"})
            else:
                return {"ok": False, "error": "provide either items=[...] or base_audio=... with notes=[...]"}

            demo_ws = ""
            if str(demo_path or "").strip() and polished_pcms:
                try:
                    demo_p, demo_ws_cand = self._safe_ws_file(demo_path)
                    demo_p.parent.mkdir(parents=True, exist_ok=True)
                    gap_z = np.zeros((int(sr * 0.28), 2), dtype=np.float32)
                    parts_d: list[Any] = []
                    for ci, pc in enumerate(polished_pcms):
                        if ci > 0:
                            parts_d.append(gap_z)
                        parts_d.append(pc)
                    demo_pcm = np.concatenate(parts_d, axis=0)
                    if _encode_pcm(demo_pcm, demo_p, td_p, "demo", "Audio Pack Demo", ""):
                        demo_ws = demo_ws_cand
                except Exception:
                    demo_ws = ""

        stats = self.audio_stats(out_paths, pitch=(mode == "pitch_notes")) if out_paths else []
        return {
            "ok": bool(out_paths) and not errors,
            "mode": mode,
            "out_dir": ws_out_dir,
            "format": fmt,
            "count": len(out_paths),
            "failed": len(errors),
            "errors": errors[:10],
            "paths": out_paths,
            "titles": out_titles,
            "demo_path": demo_ws,
            "ready_for_send_album": 2 <= len(out_paths) <= 10,
            "stats": stats,
            "elapsed_sec": round(time.monotonic() - t0, 2),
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
            mv_path = self._ws_resolve(f"tmp_dub_{uuid.uuid4().hex}.ogg")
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
            **{k: mv[k] for k in ("total_lines", "synthesized_lines", "truncated_lines")},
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
        spoken_script = " ".join(str(c.get("word") or "").strip() for c in live_clips if str(c.get("word") or "").strip())
        avail_mf: list[dict[str, Any]] = []
        if mf_p.is_file():
            try:
                mrows = _js.loads(mf_p.read_text(encoding="utf-8"))
                if isinstance(mrows, list):
                    for r in mrows[-6:]:
                        if isinstance(r, dict):
                            avail_mf.append({
                                "sent_msg_id": int(r.get("sent_msg_id") or 0),
                                "video": str(r.get("video") or ""),
                                "clips_json": str(r.get("clips_json") or ""),
                                "spoken_script": str(r.get("spoken_script") or "")[:160],
                            })
            except Exception:
                pass
        return {
            "ok": True,
            "clips_json": f"/workspace/{cj_path.name}",
            "video": f"/workspace/{chosen['video']}" if (chosen and chosen.get("video")) else "",
            "sent_msg_id": int((chosen or {}).get("sent_msg_id") or 0),
            "spoken_script": spoken_script,
            "clips": live_clips,
            "missing_files": missing_files,
            "available_mashups": avail_mf,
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

            # video: each clip through its slot with exact cumulative frame lock (zero A/V drift!)
            w = max(320, int(width or 1280) // 2 * 2)
            h = max(240, int(height or 720) // 2 * 2)
            karaoke_plan = self._plan_karaoke_windows(clips, lines_override=lines_used)
            segs = []
            cum_frames = 0
            for i, cl in enumerate(clips):
                seg_end = (starts[i + 1] if i + 1 < n else (tl_end + 0.18)) - tl0
                target_cum = max(cum_frames + 2, int(round(seg_end * 30)))
                seg_frames = target_cum - cum_frames
                cum_frames = target_cum
                seg_len = seg_frames / 30.0
                src = self._ws_resolve(cl["src"])
                ov = tdp / f"ov{i:02d}.png"
                has_ov = bool(show_lyric or show_source_badge)
                if has_ov:
                    win_line, act_rng = karaoke_plan[i] if i < len(karaoke_plan) else (lines_used[i] if i < len(lines_used) else "", None)
                    img = self._render_mashup_overlay_rgba(w, h, word=str(cl.get("word") or ""),
                                                           line=win_line or (lines_used[i] if i < len(lines_used) else ""),
                                                           source_label=str(cl.get("source_label") or ""),
                                                           clip_num=i + 1, total_clips=n,
                                                           show_source_badge=show_source_badge, show_lyric=show_lyric,
                                                           active_range=act_rng)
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
                      f"tpad=stop_mode=clone:stop_duration={seg_len + 1.0:.3f}")
                vf += ("[b];[b][1:v]overlay=0:0,setpts=PTS-STARTPTS,format=yuv420p[v]" if has_ov
                       else ",setpts=PTS-STARTPTS,format=yuv420p[v]")
                out = tdp / f"v{i:02d}.mp4"
                rr = self.ffmpeg_run(["-i", str(src), *(["-i", str(ov)] if has_ov else []), "-filter_complex", vf,
                                      "-map", "[v]", "-an", "-frames:v", str(seg_frames),
                                      "-r", "30", "-video_track_timescale", "30000",
                                      "-c:v", "libx264", "-preset", "veryfast", "-crf", "21", str(out)], timeout=90)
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
        cj_str = self._save_clips_sidecar(d_p, clips)
        return {"ok": True, "path": str(d_p), "clips_json": cj_str, "bpm": round(bpm, 1), "grid_step": round(step, 3),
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
