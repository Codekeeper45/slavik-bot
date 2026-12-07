"""Video & Audio Studio SDK mixin for the locked-down Slavik Python sandbox.

Mounted read-only at `/app/sandbox_video_helpers.py` alongside `sandbox_worker.py` inside the
Docker sandbox (and imported normally as `slavik_bot.sandbox_video_helpers` on the host).
Provides both the 7 host-bridged Studio RPCs (download_media, youtube_find_windows,
inspect_video, generate_art_to_file, tts_to_file, toster_archive_query, send_video) and
13 local FFmpeg editing/QA helpers (probe_media, preflight_verify_media, ffmpeg_run,
extract_frames, trim_media, ken_burns_clip, concat_videos, stack_videos, overlay_caption,
burn_subtitles, mix_or_replace_audio, make_video_sticker, convert_media).
"""
from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Optional


class SandboxVideoHelpersMixin:
    """Cohesive Video & Audio Studio SDK mixed into `SlavikSandboxAPI`."""

    # Provided by SlavikSandboxAPI
    def _workspace_dir(self) -> Path:  # pragma: no cover - overridden by host class
        return Path("/workspace")

    def _rpc_invoke(self, method: str, **kwargs: Any) -> Any:  # pragma: no cover
        raise NotImplementedError

    def _ws_resolve(self, path: Any) -> Path:
        p = Path(str(path))
        return p if p.is_absolute() else (self._workspace_dir() / p)

    @staticmethod
    def _find_bold_font() -> Optional[str]:
        for cand in (
            "/usr/share/fonts/truetype/inter/Inter-Bold.ttf",
            "/usr/share/fonts/truetype/paratype/PTC75F.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
            "/usr/local/lib/python3.12/site-packages/matplotlib/mpl-data/fonts/ttf/DejaVuSans-Bold.ttf",
        ):
            if Path(cand).is_file():
                return cand
        return None

    # ------------------------------------------------------------------
    # Host-bridged Studio RPCs (network/AI/egress live safely on host)
    # ------------------------------------------------------------------

    def download_media(
        self,
        source: Any,
        filename: str = "",
        start_sec: float = 0.0,
        end_sec: float = 0.0,
        max_height: int = 720,
        audio_only: bool = False,
    ) -> dict[str, Any]:
        """Download video/audio or exact [start_sec, end_sec] fragment from YouTube (uses download_ranges!),
        TikTok, X, Instagram, Reddit, direct URL, chat #msg_id, or 'vault:ID' directly into /workspace."""
        return self._rpc_invoke(
            "download_media",
            source=source,
            filename=str(filename or ""),
            start_sec=float(start_sec or 0.0),
            end_sec=float(end_sec or 0.0),
            max_height=int(max_height or 720),
            audio_only=bool(audio_only),
        )

    def youtube_find_windows(
        self, url: str, query: str, window_sec: float = 30.0, max_hits: int = 5
    ) -> dict[str, Any]:
        """Fast (~0.5s) YouTube Timecode Sniper stage 1: search timestamped captions without downloading video."""
        return self._rpc_invoke(
            "youtube_find_windows",
            url=str(url or ""),
            query=str(query or ""),
            window_sec=float(window_sec or 30.0),
            max_hits=int(max_hits or 5),
        )

    def inspect_video(
        self,
        target: Any = None,
        question: str = "",
        start_sec: float = 0.0,
        end_sec: float = 0.0,
        url: str = "",
        message_id: int = 0,
        media_id: int = 0,
    ) -> str:
        """Watch a video in motion + hear its speech via native stealth/tinsel-alpha + parallel STT.
        `target` can be a /workspace file path, public URL, or chat #msg_id."""
        fp_s = ""
        u_s = str(url or "").strip()
        mid_i = int(message_id or 0)
        if target is not None and not u_s and not mid_i and not media_id:
            if isinstance(target, int):
                mid_i = int(target)
            else:
                ts = str(target).strip()
                if ts.startswith(("http://", "https://")):
                    u_s = ts
                elif ts.lstrip("#").isdigit():
                    mid_i = int(ts.lstrip("#"))
                else:
                    fp_s = ts
        return str(
            self._rpc_invoke(
                "inspect_video",
                file_path=fp_s,
                url=u_s,
                message_id=mid_i,
                media_id=int(media_id or 0),
                start_sec=float(start_sec or 0.0),
                end_sec=float(end_sec or 0.0),
                question=str(question or ""),
            )
        )

    def generate_art_to_file(
        self,
        prompt: str,
        filename: str = "",
        refs: Optional[list[Any]] = None,
        ref_msg_ids: Optional[list[int]] = None,
        ref_media_ids: Optional[list[int]] = None,
        ref_urls: Optional[list[str]] = None,
        ref_notes: str = "",
        edit_mode: bool = False,
        use_prompt_master: bool = True,
    ) -> dict[str, Any]:
        """Generate custom art (with full refs + visual self-check) straight into /workspace WITHOUT spamming chat."""
        return self._rpc_invoke(
            "generate_art_to_file",
            prompt=str(prompt or ""),
            filename=str(filename or ""),
            refs=list(refs or []),
            ref_msg_ids=list(ref_msg_ids or []),
            ref_media_ids=list(ref_media_ids or []),
            ref_urls=list(ref_urls or []),
            ref_notes=str(ref_notes or ""),
            edit_mode=bool(edit_mode),
            use_prompt_master=bool(use_prompt_master),
        )

    def tts_to_file(
        self,
        text: str,
        filename: str = "",
        voice_id: str = "",
        style: str = "",
        scene: str = "",
        pace: str = "",
        accent: str = "",
    ) -> dict[str, Any]:
        """Synthesize Slavik's voice (Fish Audio / Gemini TTS) straight into /workspace/.ogg WITHOUT spamming chat.
        Returns {'ok': True, 'path': '/workspace/...', 'duration': float, ...}."""
        return self._rpc_invoke(
            "tts_to_file",
            text=str(text or ""),
            filename=str(filename or ""),
            voice_id=str(voice_id or ""),
            style=str(style or ""),
            scene=str(scene or ""),
            pace=str(pace or ""),
            accent=str(accent or ""),
        )

    def toster_archive_query(
        self,
        action: str = "search",
        query: str = "",
        speaker: str = "",
        video: str = "",
        date_from: str = "",
        date_to: str = "",
        order: str = "",
        t: str = "",
        sql: str = "",
        params: Optional[list[Any]] = None,
        limit: int = 6,
    ) -> dict[str, Any]:
        """Query the TosterScript fandom archive (@TosterScriptTwo, 162 videos, 57k speaker-labeled utterances)
        from python_repl. Returns exact video_id, start_sec, end_sec, link for direct download_media slicing."""
        return self._rpc_invoke(
            "toster_archive_query",
            action=str(action or "search"),
            query=str(query or ""),
            speaker=str(speaker or ""),
            video=str(video or ""),
            date_from=str(date_from or ""),
            date_to=str(date_to or ""),
            order=str(order or ""),
            t=str(t or ""),
            sql=str(sql or ""),
            params=list(params or []),
            limit=int(limit or 6),
        )

    def send_video(
        self,
        path: Any,
        caption: str = "",
        as_circle: bool = False,
        as_gif: bool = False,
        as_document: bool = False,
        codec: str = "h264",
        spoiler: bool = False,
        filename: str = "",
    ) -> dict[str, Any]:
        """Send video to Telegram in the right format: inline streaming MP4 (H.264/HEVC + faststart + thumb),
        round video_note (as_circle=True), looping GIF (as_gif=True), WebM video sticker, or arbitrary
        container verbatim (as_document=True for .mkv/.webm/.mov/.avi). Passes Preflight QA & MediaEgressGate."""
        p = self._ws_resolve(path)
        return self._rpc_invoke(
            "send_video",
            path=str(p),
            caption=str(caption or ""),
            as_circle=bool(as_circle),
            as_gif=bool(as_gif),
            as_document=bool(as_document),
            codec=str(codec or "h264"),
            spoiler=bool(spoiler),
            filename=str(filename or ""),
        )

    # ------------------------------------------------------------------
    # Local FFmpeg Studio Helpers (run offline inside Docker container)
    # ------------------------------------------------------------------

    def probe_media(self, path: Any) -> dict[str, Any]:
        """Run local ffprobe on a /workspace media file and return duration, size, codecs, fps, rotation, audio."""
        p = self._ws_resolve(path)
        if not p.is_file():
            return {"ok": False, "error": f"Файл не найден: {p}"}
        fp_bin = shutil.which("ffprobe") or "/usr/bin/ffprobe"
        r = subprocess.run(
            [fp_bin, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(p)],
            capture_output=True, text=True, timeout=20,
        )
        if r.returncode != 0:
            return {"ok": False, "error": (r.stderr or "ffprobe failed")[-300:]}
        data = json.loads(r.stdout or "{}")
        fmt = data.get("format") or {}
        streams = data.get("streams") or []
        v_st = next((s for s in streams if s.get("codec_type") == "video"), None)
        a_st = next((s for s in streams if s.get("codec_type") == "audio"), None)
        fps = 0.0
        if v_st:
            fr = str(v_st.get("avg_frame_rate") or v_st.get("r_frame_rate") or "0/1")
            if "/" in fr:
                n_s, d_s = fr.split("/", 1)
                try:
                    fps = round(float(n_s) / max(1.0, float(d_s)), 2)
                except Exception:
                    fps = 0.0
        rot = 0
        if v_st:
            try:
                rot = int((v_st.get("tags") or {}).get("rotate") or 0)
            except Exception:
                rot = 0
        return {
            "ok": True,
            "path": str(p),
            "duration": round(float(fmt.get("duration") or (v_st or {}).get("duration") or (a_st or {}).get("duration") or 0.0), 3),
            "width": int((v_st or {}).get("width") or 0),
            "height": int((v_st or {}).get("height") or 0),
            "fps": fps,
            "vcodec": str((v_st or {}).get("codec_name") or ""),
            "pix_fmt": str((v_st or {}).get("pix_fmt") or ""),
            "acodec": str((a_st or {}).get("codec_name") or ""),
            "has_audio": a_st is not None,
            "rotation": rot,
            "size_bytes": int(p.stat().st_size),
        }

    def ffmpeg_run(self, args: list[str], timeout: int = 180) -> dict[str, Any]:
        """Run local ffmpeg cleanly inside sandbox (-nostdin -hide_banner -y + nice -n 10).
        Pass argument list WITHOUT 'ffmpeg', e.g. ffmpeg_run(['-i', 'in.mkv', '-c', 'copy', 'out.mp4'])."""
        ff = shutil.which("ffmpeg") or "/usr/bin/ffmpeg"
        cmd = ["nice", "-n", "10", ff, "-nostdin", "-hide_banner", "-loglevel", "warning", "-y"] + [str(a) for a in args]
        t0 = time.monotonic()
        r = subprocess.run(
            cmd,
            cwd=str(self._workspace_dir()),
            capture_output=True,
            text=True,
            timeout=max(10, min(300, int(timeout or 180))),
        )
        return {
            "ok": r.returncode == 0,
            "returncode": int(r.returncode),
            "elapsed_sec": round(time.monotonic() - t0, 2),
            "stderr_tail": (r.stderr or "")[-1200:],
        }

    def preflight_verify_media(self, path: Any, expect_audio: bool = False) -> dict[str, Any]:
        """Quick local QA (<0.3s): verifies ffprobe streams, even dims, duration, audio, and non-black mid frame."""
        from PIL import Image as _PILImage, ImageStat as _ImageStat

        p = self._ws_resolve(path)
        info = self.probe_media(p)
        if not info.get("ok"):
            return {"ok": False, "warnings": [info.get("error", "ffprobe failed")], "info": info}
        warnings: list[str] = []
        dur = float(info.get("duration") or 0.0)
        w, h = int(info.get("width") or 0), int(info.get("height") or 0)
        if dur <= 0.08:
            warnings.append(f"Нулевая/слишком короткая длительность ({dur}с).")
        if info.get("vcodec"):
            if (w % 2 != 0) or (h % 2 != 0):
                warnings.append(f"Нечётные размеры {w}x{h} (нужны чётные для yuv420p).")
            with tempfile.TemporaryDirectory() as td:
                fr = Path(td) / "mid.jpg"
                seek = max(0.0, dur * 0.5)
                ff = shutil.which("ffmpeg") or "/usr/bin/ffmpeg"
                subprocess.run(
                    [ff, "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-ss", f"{seek:.3f}", "-i", str(p), "-frames:v", "1", "-q:v", "4", str(fr)],
                    capture_output=True, timeout=15,
                )
                if fr.is_file() and fr.stat().st_size > 150:
                    with _PILImage.open(fr) as im:
                        st = _ImageStat.Stat(im.convert("L"))
                        if float(st.stddev[0]) < 1.5 and (float(st.mean[0]) < 20.0 or float(st.mean[0]) > 238.0):
                            warnings.append(f"Средний кадр полностью пустой/чёрный (mean={st.mean[0]:.1f}, std={st.stddev[0]:.2f}).")
        if expect_audio and not info.get("has_audio"):
            warnings.append("Аудиодорожка потеряна (ожидался звук).")
        return {"ok": len(warnings) == 0, "warnings": warnings, "info": info}

    def extract_frames(
        self,
        video_path: Any,
        timestamps: Optional[list[float]] = None,
        count: int = 6,
        start_sec: float = 0.0,
        end_sec: float = 0.0,
        out_dir: str = "",
        contact_sheet: bool = True,
    ) -> dict[str, Any]:
        """Extract exact frames via local ffmpeg into /workspace/frames_* and optionally build a
        timestamped contact sheet JPEG so you can inspect fine details/text with inspect_image() or ocr_boxes()."""
        from PIL import Image as _PILImage, ImageDraw as _PILDraw, ImageFont as _PILFont

        p = self._ws_resolve(video_path)
        info = self.probe_media(p)
        if not info.get("ok"):
            return {"ok": False, "error": info.get("error", "probe failed")}
        dur = float(info.get("duration") or 0.0)
        s0 = max(0.0, float(start_sec or 0.0))
        e0 = float(end_sec or 0.0) if float(end_sec or 0.0) > s0 + 0.05 else (dur if dur > s0 + 0.05 else s0 + 5.0)
        if timestamps:
            stamps = [max(0.0, float(t)) for t in timestamps][:16]
        else:
            n = max(1, min(12, int(count or 6)))
            span = max(0.2, e0 - s0)
            stamps = [round(s0 + span * ((i + 0.5) / n), 2) for i in range(n)] if n > 1 else [round(s0, 2)]

        od = self._ws_resolve(out_dir) if out_dir else (self._workspace_dir() / f"frames_{p.stem[:18]}_{uuid.uuid4().hex[:5]}")
        od.mkdir(parents=True, exist_ok=True)
        try:
            od.chmod(0o777)
        except OSError:
            pass
        frames: list[dict[str, Any]] = []
        tiles: list[tuple[float, Any]] = []
        for idx, ts in enumerate(stamps, 1):
            fp_f = od / f"f_{idx:02d}_{ts:.2f}s.jpg"
            rr = self.ffmpeg_run(["-ss", f"{ts:.3f}", "-i", str(p), "-frames:v", "1", "-q:v", "3", str(fp_f)], timeout=20)
            if rr["ok"] and fp_f.is_file() and fp_f.stat().st_size > 150:
                frames.append({"path": str(fp_f), "t": ts})
                if contact_sheet:
                    with _PILImage.open(fp_f) as im:
                        rgb = im.convert("RGB")
                        rgb.thumbnail((420, 420), _PILImage.Resampling.LANCZOS)
                        tiles.append((ts, rgb.copy()))

        sheet_path = ""
        if contact_sheet and tiles:
            cols = 2 if len(tiles) <= 4 else (3 if len(tiles) <= 6 else 4)
            rows = (len(tiles) + cols - 1) // cols
            tw = max(t[1].width for t in tiles)
            th = max(t[1].height for t in tiles)
            pad = 6
            sheet = _PILImage.new("RGB", (cols * tw + (cols + 1) * pad, rows * th + (rows + 1) * pad), (18, 18, 22))
            draw = _PILDraw.Draw(sheet)
            fp_font = self._find_bold_font()
            font = _PILFont.truetype(fp_font, 16) if fp_font else _PILFont.load_default()
            for idx, (ts, im) in enumerate(tiles):
                r_i, c_i = divmod(idx, cols)
                x = pad + c_i * (tw + pad) + (tw - im.width) // 2
                y = pad + r_i * (th + pad) + (th - im.height) // 2
                sheet.paste(im, (x, y))
                lbl = f"{int(ts) // 60:02d}:{ts % 60:04.1f}"
                draw.rectangle((x + 4, y + 4, x + 82, y + 26), fill=(0, 0, 0))
                draw.text((x + 8, y + 6), lbl, fill=(255, 240, 120), font=font)
            sp_out = od / "sheet_contact.jpg"
            sheet.save(sp_out, format="JPEG", quality=86, optimize=True)
            sheet_path = str(sp_out)
        return {"ok": bool(frames), "dir": str(od), "frames": frames, "contact_sheet": sheet_path}

    def trim_media(
        self,
        src: Any,
        dst: Any,
        start_sec: float = 0.0,
        end_sec: float = 0.0,
        speed: float = 1.0,
        mute: bool = False,
    ) -> dict[str, Any]:
        """Trim and optionally speed up/slow down or mute a video/audio file cleanly."""
        s_p, d_p = self._ws_resolve(src), self._ws_resolve(dst)
        info = self.probe_media(s_p)
        if not info.get("ok"):
            return info
        s0 = max(0.0, float(start_sec or 0.0))
        e0 = max(0.0, float(end_sec or 0.0))
        spd = max(0.25, min(4.0, float(speed or 1.0)))
        args: list[str] = []
        if s0 > 0.05:
            args += ["-ss", f"{s0:.3f}"]
        args += ["-i", str(s_p)]
        if e0 > s0 + 0.05:
            args += ["-t", f"{e0 - s0:.3f}"]
        if abs(spd - 1.0) < 0.01 and not mute and s_p.suffix.lower() == d_p.suffix.lower():
            args += ["-c", "copy", str(d_p)]
            rr = self.ffmpeg_run(args)
            if rr["ok"]:
                return {**rr, "path": str(d_p), "info": self.probe_media(d_p)}
        vf = f"setpts=PTS/{spd:.4f},pad=ceil(iw/2)*2:ceil(ih/2)*2"
        args_re = []
        if s0 > 0.05:
            args_re += ["-ss", f"{s0:.3f}"]
        args_re += ["-i", str(s_p)]
        if e0 > s0 + 0.05:
            args_re += ["-t", f"{e0 - s0:.3f}"]
        args_re += ["-vf", vf, "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p", "-threads", "2"]
        if mute or not info.get("has_audio"):
            args_re += ["-an"]
        else:
            at_parts: list[str] = []
            rem = spd
            while rem > 2.0:
                at_parts.append("atempo=2.0")
                rem /= 2.0
            while rem < 0.5:
                at_parts.append("atempo=0.5")
                rem /= 0.5
            at_parts.append(f"atempo={rem:.4f}")
            args_re += ["-af", ",".join(at_parts), "-c:a", "aac", "-b:a", "128k"]
        args_re.append(str(d_p))
        rr = self.ffmpeg_run(args_re)
        return {**rr, "path": str(d_p), "info": self.probe_media(d_p) if rr["ok"] else {}}

    def ken_burns_clip(
        self,
        image_path: Any,
        dst: Any,
        duration: float = 3.0,
        width: int = 720,
        height: int = 1280,
        fps: int = 30,
        zoom_start: float = 1.0,
        zoom_end: float = 1.14,
        pan: str = "center",
    ) -> dict[str, Any]:
        """Turn a still image/generated art into a smooth 9:16 (or custom) Ken Burns motion clip with silent audio."""
        s_p, d_p = self._ws_resolve(image_path), self._ws_resolve(dst)
        dur = max(0.5, min(30.0, float(duration or 3.0)))
        w = max(128, int(width or 720) // 2 * 2)
        h = max(128, int(height or 1280) // 2 * 2)
        f = max(15, min(60, int(fps or 30)))
        frames = max(15, int(round(dur * f)))
        z0 = max(1.0, float(zoom_start or 1.0))
        z1 = max(1.0, float(zoom_end or 1.14))
        z_expr = f"{z0:.3f}+({z1 - z0:.4f})*on/{frames}"
        x_expr = "iw/2-(iw/zoom/2)"
        if pan == "left":
            x_expr = f"(iw-iw/zoom)*(1-on/{frames})"
        elif pan == "right":
            x_expr = f"(iw-iw/zoom)*(on/{frames})"
        y_expr = "ih/2-(ih/zoom/2)"
        vf = (
            f"scale={w * 2}:{h * 2}:force_original_aspect_ratio=increase,crop={w * 2}:{h * 2},"
            f"zoompan=z='{z_expr}':x='{x_expr}':y='{y_expr}':d={frames}:s={w}x{h}:fps={f},format=yuv420p"
        )
        rr = self.ffmpeg_run([
            "-loop", "1", "-i", str(s_p),
            "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100",
            "-t", f"{dur:.3f}", "-vf", vf,
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "128k", "-shortest", "-threads", "2", str(d_p),
        ])
        return {**rr, "path": str(d_p), "info": self.probe_media(d_p) if rr["ok"] else {}}

    def concat_videos(
        self,
        paths: list[Any],
        dst: Any,
        width: Optional[int] = None,
        height: Optional[int] = None,
        fps: int = 30,
        xfade_sec: float = 0.0,
        normalize_audio: bool = True,
    ) -> dict[str, Any]:
        """Concatenate clips from mixed platforms (YouTube/TikTok/X/KenBurns), auto-normalizing
        resolution, SAR, FPS, missing audio (inserts anullsrc), and loudness (loudnorm)."""
        if not paths:
            return {"ok": False, "error": "Пустой список клипов для concat_videos."}
        ps = [self._ws_resolve(x) for x in paths]
        d_p = self._ws_resolve(dst)
        infos = [self.probe_media(p) for p in ps]
        for p, inf in zip(ps, infos):
            if not inf.get("ok"):
                return {"ok": False, "error": f"Не прочитан клип {p.name}: {inf.get('error')}"}
        w = int(width or infos[0].get("width") or 720) // 2 * 2
        h = int(height or infos[0].get("height") or 1280) // 2 * 2
        f = max(15, min(60, int(fps or 30)))

        args: list[str] = []
        f_parts: list[str] = []
        v_labels: list[str] = []
        a_labels: list[str] = []
        for idx, (p, inf) in enumerate(zip(ps, infos)):
            args += ["-i", str(p)]
            f_parts.append(
                f"[{idx}:v]scale={w}:{h}:force_original_aspect_ratio=decrease,"
                f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color=black,setsar=1,setpts=PTS-STARTPTS,fps={f},format=yuv420p[v{idx}]"
            )
            v_labels.append(f"[v{idx}]")
            if inf.get("has_audio"):
                anorm = ",dynaudnorm=f=150:g=15:p=0.9:m=10" if normalize_audio else ""
                f_parts.append(f"[{idx}:a]aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo{anorm},asetpts=PTS-STARTPTS[a{idx}]")
            else:
                dur_c = max(0.2, float(inf.get("duration") or 1.0))
                f_parts.append(f"anullsrc=channel_layout=stereo:sample_rate=44100,atrim=0:{dur_c:.3f},aformat=sample_fmts=fltp:channel_layouts=stereo,asetpts=PTS-STARTPTS[a{idx}]")
            a_labels.append(f"[a{idx}]")

        xf = max(0.0, min(1.0, float(xfade_sec or 0.0)))
        if xf >= 0.08 and len(ps) >= 2:
            cur_v, cur_a = v_labels[0], a_labels[0]
            offset = max(0.1, float(infos[0].get("duration") or 1.0) - xf)
            for idx in range(1, len(ps)):
                nv, na = f"[xv{idx}]", f"[xa{idx}]"
                f_parts.append(f"{cur_v}{v_labels[idx]}xfade=transition=fade:duration={xf:.3f}:offset={offset:.3f},fps={f}{nv}")
                f_parts.append(f"{cur_a}{a_labels[idx]}acrossfade=d={xf:.3f}{na}")
                cur_v, cur_a = nv, na
                offset += max(0.1, float(infos[idx].get("duration") or 1.0) - xf)
            out_v, out_a = cur_v, cur_a
        else:
            inter = "".join(f"{v}{a}" for v, a in zip(v_labels, a_labels))
            f_parts.append(f"{inter}concat=n={len(ps)}:v=1:a=1[vout][aout]")
            out_v, out_a = "[vout]", "[aout]"

        args += [
            "-filter_complex", ";".join(f_parts),
            "-map", out_v, "-map", out_a,
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "128k", "-threads", "2", str(d_p),
        ]
        rr = self.ffmpeg_run(args, timeout=240)
        return {**rr, "path": str(d_p), "info": self.probe_media(d_p) if rr["ok"] else {}}

    def stack_videos(
        self,
        first_path: Any,
        second_path: Any,
        dst: Any,
        layout: str = "vstack",
        width: int = 720,
        height: int = 1280,
        fps: int = 30,
    ) -> dict[str, Any]:
        """Split-screen / reaction stack of two videos ('vstack' top/bottom or 'hstack' left/right)."""
        p1, p2, d_p = self._ws_resolve(first_path), self._ws_resolve(second_path), self._ws_resolve(dst)
        w = max(256, int(width or 720) // 2 * 2)
        h = max(256, int(height or 1280) // 2 * 2)
        f = max(15, min(60, int(fps or 30)))
        if str(layout).lower() == "hstack":
            tw, th = (w // 2) // 2 * 2, h
            stack_op = "hstack=inputs=2"
        else:
            tw, th = w, (h // 2) // 2 * 2
            stack_op = "vstack=inputs=2"
        fc = (
            f"[0:v]scale={tw}:{th}:force_original_aspect_ratio=increase,crop={tw}:{th},setsar=1,fps={f}[v0];"
            f"[1:v]scale={tw}:{th}:force_original_aspect_ratio=increase,crop={tw}:{th},setsar=1,fps={f}[v1];"
            f"[v0][v1]{stack_op},format=yuv420p[vout]"
        )
        i1 = self.probe_media(p1)
        args = ["-i", str(p1), "-i", str(p2), "-filter_complex", fc, "-map", "[vout]"]
        if i1.get("has_audio"):
            args += ["-map", "0:a?", "-c:a", "aac", "-b:a", "128k"]
        else:
            args += ["-map", "1:a?", "-c:a", "aac", "-b:a", "128k"]
        args += ["-shortest", "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-threads", "2", str(d_p)]
        rr = self.ffmpeg_run(args, timeout=180)
        return {**rr, "path": str(d_p), "info": self.probe_media(d_p) if rr["ok"] else {}}

    def _render_caption_rgba(self, width: int, height: int, *, top_text: str = "", bottom_text: str = "", font_size: int = 0) -> Any:
        from PIL import Image as _PILImage, ImageDraw as _PILDraw, ImageFont as _PILFont

        canvas = _PILImage.new("RGBA", (width, height), (0, 0, 0, 0))
        draw = _PILDraw.Draw(canvas)
        fp_font = self._find_bold_font()
        fs = int(font_size) if int(font_size or 0) > 0 else max(22, min(54, int(width / 15)))
        font = _PILFont.truetype(fp_font, fs) if fp_font else _PILFont.load_default()
        sw = max(3, fs // 8)
        max_w = int(width * 0.88)

        def _wrap(txt: str) -> list[str]:
            words = str(txt or "").strip().split()
            if not words:
                return []
            lns: list[str] = []
            cur = words[0]
            for wd in words[1:]:
                cand = f"{cur} {wd}"
                bb = draw.textbbox((0, 0), cand, font=font, stroke_width=sw)
                if (bb[2] - bb[0]) <= max_w:
                    cur = cand
                else:
                    lns.append(cur)
                    cur = wd
            lns.append(cur)
            return lns

        def _draw_block(txt: str, is_top: bool) -> None:
            lns = _wrap(txt)
            if not lns:
                return
            line_h = int(fs * 1.22)
            total_h = line_h * len(lns)
            y = int(height * 0.08) if is_top else max(int(height * 0.08), int(height * 0.84) - total_h)
            for ln in lns:
                bb = draw.textbbox((0, 0), ln, font=font, stroke_width=sw)
                x = (width - (bb[2] - bb[0])) // 2
                draw.text((x, y), ln, font=font, fill=(255, 255, 255, 255), stroke_width=sw, stroke_fill=(0, 0, 0, 245))
                y += line_h

        if top_text:
            _draw_block(top_text, True)
        if bottom_text:
            _draw_block(bottom_text, False)
        return canvas

    def overlay_caption(
        self,
        src: Any,
        dst: Any,
        top_text: str = "",
        bottom_text: str = "",
        start_sec: float = 0.0,
        end_sec: float = 0.0,
        font_size: int = 0,
    ) -> dict[str, Any]:
        """Burn crisp bold Cyrillic outlined captions via Pillow RGBA PNG + ffmpeg overlay (zero drawtext bugs)."""
        s_p, d_p = self._ws_resolve(src), self._ws_resolve(dst)
        info = self.probe_media(s_p)
        if not info.get("ok"):
            return info
        w, h = max(128, int(info.get("width") or 720)), max(128, int(info.get("height") or 1280))
        with tempfile.TemporaryDirectory() as td:
            ov = Path(td) / "cap.png"
            self._render_caption_rgba(w, h, top_text=top_text, bottom_text=bottom_text, font_size=font_size).save(ov, "PNG")
            en = f":enable='between(t,{float(start_sec):.3f},{float(end_sec):.3f})'" if float(end_sec or 0.0) > float(start_sec or 0.0) else ""
            rr = self.ffmpeg_run([
                "-i", str(s_p), "-i", str(ov),
                "-filter_complex", f"[0:v][1:v]overlay=0:0{en},format=yuv420p[vout]",
                "-map", "[vout]", "-map", "0:a?",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                "-c:a", "copy", "-threads", "2", str(d_p),
            ])
        return {**rr, "path": str(d_p), "info": self.probe_media(d_p) if rr["ok"] else {}}

    def burn_subtitles(
        self,
        src: Any,
        dst: Any,
        cues: list[tuple[float, float, str]],
        font_size: int = 0,
        position: str = "bottom",
    ) -> dict[str, Any]:
        """Burn dynamic timecoded TikTok Cyrillic subtitles `[(start_s, end_s, text), ...]` cleanly via Pillow overlays."""
        s_p, d_p = self._ws_resolve(src), self._ws_resolve(dst)
        info = self.probe_media(s_p)
        if not info.get("ok"):
            return info
        valid_cues = [(max(0.0, float(a)), max(0.0, float(b)), str(t).strip()) for a, b, t in (cues or []) if str(t).strip() and float(b) > float(a)]
        if not valid_cues:
            return {"ok": False, "error": "Нет валидных реплик (start, end, text) для burn_subtitles."}
        w, h = max(128, int(info.get("width") or 720)), max(128, int(info.get("height") or 1280))
        is_top = str(position or "bottom").lower() == "top"
        with tempfile.TemporaryDirectory() as td:
            args: list[str] = ["-i", str(s_p)]
            fc_parts: list[str] = []
            cur = "[0:v]"
            for idx, (st_s, en_s, txt) in enumerate(valid_cues[:24], 1):
                ov = Path(td) / f"sub_{idx}.png"
                im = self._render_caption_rgba(
                    w, h, top_text=(txt if is_top else ""), bottom_text=("" if is_top else txt), font_size=font_size
                )
                im.save(ov, "PNG")
                args += ["-i", str(ov)]
                nxt = f"[v{idx}]"
                fc_parts.append(f"{cur}[{idx}:v]overlay=0:0:enable='between(t,{st_s:.3f},{en_s:.3f})'{nxt}")
                cur = nxt
            fc_parts.append(f"{cur}format=yuv420p[vout]")
            args += [
                "-filter_complex", ";".join(fc_parts),
                "-map", "[vout]", "-map", "0:a?",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                "-c:a", "copy", "-threads", "2", str(d_p),
            ]
            rr = self.ffmpeg_run(args, timeout=240)
        return {**rr, "path": str(d_p), "info": self.probe_media(d_p) if rr["ok"] else {}}

    def mix_or_replace_audio(
        self,
        video_path: Any,
        audio_path: Any,
        dst: Any,
        mode: str = "replace",
        video_vol: float = 0.25,
        audio_vol: float = 1.0,
        loop_audio: bool = False,
    ) -> dict[str, Any]:
        """Replace, mix, or auto-duck ('duck' via sidechaincompress) audio onto a video."""
        v_p, a_p, d_p = self._ws_resolve(video_path), self._ws_resolve(audio_path), self._ws_resolve(dst)
        v_info = self.probe_media(v_p)
        if not v_info.get("ok"):
            return v_info
        m = str(mode or "replace").strip().lower()
        args: list[str] = ["-i", str(v_p)]
        if loop_audio:
            args += ["-stream_loop", "-1"]
        args += ["-i", str(a_p)]
        if m == "replace" or not v_info.get("has_audio"):
            args += [
                "-map", "0:v:0", "-map", "1:a:0",
                "-c:v", "copy", "-c:a", "aac", "-b:a", "128k",
                "-shortest", "-threads", "2", str(d_p),
            ]
        elif m == "duck":
            fc = (
                f"[1:a]aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo,volume={float(audio_vol):.2f},asplit=2[vo][sc];"
                f"[0:a]aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo,volume=0.90[bg];"
                f"[bg][sc]sidechaincompress=threshold=0.03:ratio=8:attack=20:release=350[ducked];"
                f"[ducked][vo]amix=inputs=2:duration=first:dropout_transition=2,alimiter=limit=0.95[aout]"
            )
            args += [
                "-filter_complex", fc,
                "-map", "0:v:0", "-map", "[aout]",
                "-c:v", "copy", "-c:a", "aac", "-b:a", "128k",
                "-shortest", "-threads", "2", str(d_p),
            ]
        else:
            fc = (
                f"[0:a]volume={float(video_vol):.2f}[a0];"
                f"[1:a]volume={float(audio_vol):.2f}[a1];"
                "[a0][a1]amix=inputs=2:duration=first:dropout_transition=2[aout]"
            )
            args += [
                "-filter_complex", fc,
                "-map", "0:v:0", "-map", "[aout]",
                "-c:v", "copy", "-c:a", "aac", "-b:a", "128k",
                "-shortest", "-threads", "2", str(d_p),
            ]
        rr = self.ffmpeg_run(args, timeout=180)
        return {**rr, "path": str(d_p), "info": self.probe_media(d_p) if rr["ok"] else {}}

    def make_video_sticker(
        self,
        src: Any,
        dst: Any,
        start_sec: float = 0.0,
        duration: float = 2.9,
        text: str = "",
    ) -> dict[str, Any]:
        """Build a Telegram-compliant WebM (VP9) video sticker (<=512px, <=3s, <=256KB, no audio)."""
        s_p, d_p = self._ws_resolve(src), self._ws_resolve(dst)
        if d_p.suffix.lower() != ".webm":
            d_p = d_p.with_suffix(".webm")
        dur = max(0.3, min(2.95, float(duration or 2.9)))
        with tempfile.TemporaryDirectory() as td:
            in_for_enc = s_p
            if text.strip():
                tmp_cap = Path(td) / "capped.mp4"
                self.trim_media(s_p, tmp_cap, start_sec=start_sec, end_sec=start_sec + dur, mute=True)
                if tmp_cap.is_file():
                    tmp_sub = Path(td) / "subbed.mp4"
                    self.overlay_caption(tmp_cap, tmp_sub, bottom_text=text.strip())
                    if tmp_sub.is_file():
                        in_for_enc = tmp_sub
                        start_sec = 0.0
            for crf in ("34", "40", "46", "52"):
                args = []
                if float(start_sec or 0.0) > 0.05:
                    args += ["-ss", f"{float(start_sec):.3f}"]
                args += [
                    "-i", str(in_for_enc), "-t", f"{dur:.2f}", "-an",
                    "-vf", "scale='if(gt(iw,ih),512,-2)':'if(gt(iw,ih),-2,512)',fps=24",
                    "-c:v", "libvpx-vp9", "-b:v", "0", "-crf", crf, "-deadline", "good", "-cpu-used", "4",
                    "-threads", "2", str(d_p),
                ]
                rr = self.ffmpeg_run(args, timeout=120)
                if rr["ok"] and d_p.is_file() and d_p.stat().st_size <= 255_000:
                    return {**rr, "path": str(d_p), "size_bytes": int(d_p.stat().st_size), "info": self.probe_media(d_p)}
        return {"ok": d_p.is_file(), "path": str(d_p), "size_bytes": int(d_p.stat().st_size) if d_p.is_file() else 0}

    def convert_media(self, src: Any, dst: Any, container: str = "mkv") -> dict[str, Any]:
        """Convert video/audio into any requested format: mkv|mp4|webm|mov|gif|opus|mp3|wav."""
        s_p, d_p = self._ws_resolve(src), self._ws_resolve(dst)
        c = str(container or d_p.suffix.lstrip(".") or "mkv").strip().lower()
        if c == "opus":
            rr = self.ffmpeg_run(["-i", str(s_p), "-vn", "-c:a", "libopus", "-b:a", "96k", str(d_p)])
        elif c == "mp3":
            rr = self.ffmpeg_run(["-i", str(s_p), "-vn", "-c:a", "libmp3lame", "-q:a", "3", str(d_p)])
        elif c == "wav":
            rr = self.ffmpeg_run(["-i", str(s_p), "-vn", "-c:a", "pcm_s16le", str(d_p)])
        elif c == "gif":
            rr = self.ffmpeg_run([
                "-i", str(s_p), "-an",
                "-vf", "fps=15,scale='min(480,iw)':-1:flags=lanczos,split[s0][s1];[s0]palettegen[p];[s1][p]paletteuse",
                str(d_p),
            ])
        elif c == "webm":
            rr = self.ffmpeg_run([
                "-i", str(s_p), "-c:v", "libvpx-vp9", "-crf", "32", "-b:v", "0", "-cpu-used", "5",
                "-c:a", "libopus", "-b:a", "96k", "-threads", "2", str(d_p),
            ])
        elif c in ("mp4", "mov"):
            rr = self.ffmpeg_run([
                "-i", str(s_p), "-vf", "pad=ceil(iw/2)*2:ceil(ih/2)*2",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", "-threads", "2", str(d_p),
            ])
        else:
            rr = self.ffmpeg_run(["-i", str(s_p), "-c", "copy", str(d_p)])
            if not rr["ok"]:
                rr = self.ffmpeg_run([
                    "-i", str(s_p), "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p",
                    "-c:a", "libopus", "-b:a", "96k", "-threads", "2", str(d_p),
                ])
        return {**rr, "path": str(d_p), "info": self.probe_media(d_p) if rr["ok"] else {}}


class TavilySandboxClient:
    """First-class Tavily Web Search API client inside the isolated Python sandbox.
    Proxies all calls securely through host-side RPC (key never enters container; SSRF & safety enforced)."""

    def __init__(self, api: Any) -> None:
        self._api = api

    def raw(self, endpoint: str, payload: Optional[dict[str, Any]] = None, **kwargs: Any) -> dict[str, Any]:
        """Direct POST to api.tavily.com/{endpoint} ('search'|'extract'|'crawl'|'map')."""
        return self._api.tavily_api(endpoint, payload, **kwargs)

    def search(
        self,
        query: str,
        *,
        topic: str = "general",
        time_range: str = "",
        max_results: int = 5,
        search_depth: str = "basic",
        include_answer: bool = True,
        include_raw_content: bool = False,
        include_images: bool = False,
        include_domains: Optional[list[str]] = None,
        exclude_domains: Optional[list[str]] = None,
        **extra: Any,
    ) -> dict[str, Any]:
        """Raw Tavily /search returning full JSON (answer, results[{title,url,content,raw_content,score,published_date}], images)."""
        payload: dict[str, Any] = {
            "query": str(query),
            "topic": topic,
            "max_results": int(max_results),
            "search_depth": search_depth,
            "include_answer": bool(include_answer),
        }
        if time_range:
            payload["time_range"] = time_range
        if include_raw_content:
            payload["include_raw_content"] = "markdown" if include_raw_content is True else include_raw_content
        if include_images:
            payload["include_images"] = True
            payload["include_image_descriptions"] = True
        if include_domains:
            payload["include_domains"] = list(include_domains)
        if exclude_domains:
            payload["exclude_domains"] = list(exclude_domains)
        payload.update(extra)
        return self._api.tavily_api("search", payload)

    def extract(
        self,
        urls: list[str] | str,
        *,
        extract_depth: str = "basic",
        format: str = "markdown",
        include_images: bool = False,
        **extra: Any,
    ) -> dict[str, Any]:
        """Raw Tavily /extract returning full markdown pages + failed_results (1..5 URLs)."""
        u_list = [urls] if isinstance(urls, str) else list(urls)
        payload: dict[str, Any] = {
            "urls": u_list[:5],
            "extract_depth": extract_depth,
            "format": format,
            "include_images": bool(include_images),
        }
        payload.update(extra)
        return self._api.tavily_api("extract", payload)

    def crawl(self, url: str, *, instructions: str = "", max_depth: int = 2, limit: int = 8, **extra: Any) -> dict[str, Any]:
        """Raw Tavily /crawl across a site section (up to 8 pages)."""
        payload: dict[str, Any] = {"url": str(url), "max_depth": int(max_depth), "limit": int(limit)}
        if instructions:
            payload["instructions"] = str(instructions)
        payload.update(extra)
        return self._api.tavily_api("crawl", payload)

    def map(self, url: str, *, instructions: str = "", max_depth: int = 2, limit: int = 40, **extra: Any) -> dict[str, Any]:
        """Raw Tavily /map returning site URLs (up to 40)."""
        payload: dict[str, Any] = {"url": str(url), "max_depth": int(max_depth), "limit": int(limit)}
        if instructions:
            payload["instructions"] = str(instructions)
        payload.update(extra)
        return self._api.tavily_api("map", payload)

    def help(self) -> str:
        return (
            "Tavily Web Search API (встроен в песочницу поверх безопасного RPC):\n"
            "- tavily.search(query, topic='general'|'news'|'finance', time_range='day'|'week'|'month'|'year', max_results=5, search_depth='basic'|'advanced', include_domains=[...], exclude_domains=[...], include_raw_content=False)\n"
            "- tavily.extract(urls, extract_depth='basic'|'advanced', format='markdown')\n"
            "- tavily.crawl(url, instructions='', max_depth=2, limit=8)\n"
            "- tavily.map(url, instructions='', max_depth=2, limit=40)\n"
            "- tavily.raw('search'|'extract'|'crawl'|'map', payload_dict) — сырой POST в Tavily REST API"
        )
