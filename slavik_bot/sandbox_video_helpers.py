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

import functools
import json
import math
import os
import shutil
import subprocess
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Optional, Sequence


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
            "/usr/share/fonts/dejavu-sans-fonts/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/julietaula-montserrat-fonts/Montserrat-Bold.otf",
            "/usr/share/fonts/google-droid-sans-fonts/DroidSans-Bold.ttf",
        ):
            if Path(cand).is_file():
                return cand
        return None

    # ------------------------------------------------------------------
    # Host-bridged Studio RPCs (network/AI/egress live safely on host)
    # ------------------------------------------------------------------

    def stage_media(self, source: Any, filename: str = "") -> dict[str, Any]:
        """Stage a chat message attachment (#msg_id or {'kind': 'message', 'msg_id': ...}),
        vault item ('vault:ID' or {'kind': 'vault', 'media_id': ...}), or avatar
        ({'kind': 'avatar', 'user': ..., 'index': 0} / {'kind': 'avatar', 'ref': 'A-1'})
        into /workspace with permission checks, SHA-256, provenance, and compact probe."""
        return self._rpc_invoke("stage_media", source=source, filename=str(filename or ""))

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
        """Watch a video in motion + hear its speech via native Meta Muse Ember + parallel STT.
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

    def ocr_vlm(self, target: Any, hint: str = "") -> str:
        """Multimodal VLM OCR via Meta Muse Ember (reads stylized Russian/Latin text, memes, stickers,
        tiny nameplates & screenshots where local Tesseract struggles). `target`: /workspace path or #msg_id."""
        return str(self._rpc_invoke("ocr_vlm", target=target, hint=str(hint or "")))

    def inspect_pdf(self, target: Any, question: str = "") -> str:
        """Native PDF / document inspection via Meta Muse Ember (reads scanned PDFs, tables, charts & diagrams
        without losing layout). `target`: /workspace/*.pdf path or chat #msg_id with a PDF attachment."""
        return str(self._rpc_invoke("inspect_pdf", target=target, question=str(question or "")))

    def click_bot_button(self, message_id: int = 0, button_text: str = "", row: int = -1, col: int = -1) -> str:
        """Click an inline/reply button on a Telegram bot message (#msg_id) or list its buttons."""
        return str(self._rpc_invoke("click_bot_button", message_id=int(message_id or 0), button_text=str(button_text or ""), row=int(row), col=int(col)))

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
        aspect_ratio: str = "",
        observe: bool = False,
        participant_names=None, pack="auto", size="", edit_box=None, mask_path="", review="auto",
        include_sender_avatar=False,
    ) -> dict[str, Any]:
        """Generate custom art (with full refs + visual self-check) straight into /workspace WITHOUT spamming chat."""
        return self._rpc_invoke(
            "generate_art_to_file",
            participant_names=list(participant_names or []), pack=pack, size=size, edit_box=edit_box,
            mask_path=mask_path, review=review, include_sender_avatar=include_sender_avatar,
            prompt=str(prompt or ""),
            filename=str(filename or ""),
            refs=list(refs or []),
            ref_msg_ids=list(ref_msg_ids or []),
            ref_media_ids=list(ref_media_ids or []),
            ref_urls=list(ref_urls or []),
            ref_notes=str(ref_notes or ""),
            edit_mode=bool(edit_mode),
            use_prompt_master=bool(use_prompt_master),
            aspect_ratio=str(aspect_ratio or ""),
            observe=bool(observe),
        )

    def generate_arts_to_files(
        self,
        items: list[dict[str, Any]],
        concurrency: int = 3,
    ) -> dict[str, Any]:
        """Generate 1..6 custom arts in parallel on the host straight into /workspace in ONE RPC call.

        Each item dict supports: prompt (required), filename, refs, ref_msg_ids, ref_media_ids,
        ref_urls, ref_notes, edit_mode, use_prompt_master, aspect_ratio.
        Quotas are charged upfront and refunded individually for any failed item.
        """
        return self._rpc_invoke(
            "generate_arts_to_files",
            items=list(items or []),
            concurrency=int(concurrency or 3),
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
        workspace_only: bool = False,
    ) -> dict[str, Any]:
        """Render to a project artifact or a workspace file.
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
            workspace_only=bool(workspace_only),
        )

    def tts_to_files(self, items, concurrency=3, workspace_only=False):
        """Standalone single-file adapters. The connected worker overrides this with a batch RPC."""
        results = [self.tts_to_file(**dict(item, workspace_only=workspace_only or item.get("workspace_only", False)))
                   for item in items]
        succeeded = sum(bool(r.get("ok")) for r in results)
        return dict(ok=succeeded == len(items), succeeded=succeeded, failed=len(items) - succeeded, results=results)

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
        offset: int = 0,
        exact_only: bool = False,
        meaning: bool = True,
        queries: Optional[list[str]] = None,
        role: str = "",
        winner: str = "",
        tie: bool = False,
        nominated_min: int = 0,
    ) -> dict[str, Any]:
        """Query the TosterScript fandom archive (@TosterScriptTwo: speaker-labeled lines of every stream, index of games)
        from python_repl. Actions as in the toster_archive tool, `games` and `scan` included. Returns exact video_id, start_sec, end_sec, link for direct download_media slicing."""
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
            offset=int(offset or 0),
            exact_only=bool(exact_only),
            meaning=bool(meaning),
            queries=[str(q) for q in (queries or [])],
            role=str(role or ""),
            winner=str(winner or ""),
            tie=bool(tie),
            nominated_min=int(nominated_min or 0),
        )

    def video_to_meme(
        self,
        message_id: int = 0,
        output_format: str = "gif",
        subtitle_text: Optional[str] = "auto",
        top_text: str = "",
        start_sec: float = 0.0,
        duration_sec: float = 0.0,
        add_to_pack: bool = True,
        emoji: str = "😂",
        circle_mask: Optional[bool] = None,
        caption: str = "",
    ) -> dict[str, Any]:
        """Turn a chat video/circle into a subtitled GIF or WebM video sticker."""
        return self._rpc_invoke(
            "video_to_meme",
            message_id=int(message_id or 0),
            output_format=str(output_format or "gif"),
            subtitle_text=subtitle_text,
            top_text=str(top_text or ""),
            start_sec=float(start_sec or 0.0),
            duration_sec=float(duration_sec or 0.0),
            add_to_pack=bool(add_to_pack),
            emoji=str(emoji or "😂"),
            circle_mask=circle_mask,
            caption=str(caption or ""),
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

    def search_music(
        self,
        query: str,
        limit: int = 6,
        source: str = "youtube",
        max_duration_sec: int = 900,
    ) -> dict[str, Any]:
        """Search music tracks, edit audios, slowed/reverb remixes, phonk, or SFX on YouTube or SoundCloud (~2s).
        Returns [{title, url, duration, channel, platform, id}] ready for download_audio()."""
        return self._rpc_invoke(
            "search_music",
            query=str(query or ""),
            limit=int(limit or 6),
            source=str(source or "youtube"),
            max_duration_sec=int(max_duration_sec or 900),
        )

    def download_audio(
        self,
        query_or_url: str,
        filename: str = "",
        start_sec: float = 0.0,
        end_sec: float = 0.0,
        platform: str = "youtube",
    ) -> dict[str, Any]:
        """Download ANY song, edit audio, or SFX straight into /workspace by direct URL (YouTube, SoundCloud,
        TikTok, Instagram, X, Reddit, .mp3/.ogg/.wav) OR by plain search query (e.g. 'Paparazzi Alximo slowed edit audio')."""
        return self._rpc_invoke(
            "download_audio",
            query_or_url=str(query_or_url or ""),
            filename=str(filename or ""),
            start_sec=float(start_sec or 0.0),
            end_sec=float(end_sec or 0.0),
            platform=str(platform or "youtube"),
        )

    def kimo_status(self) -> dict[str, Any]:
        """Check availability and version of external headless Kimo Rust MCP video editor on the host."""
        return self._rpc_invoke("kimo_status")

    def kimo_tools(self, query: str = "", limit: int = 15) -> dict[str, Any]:
        """List Kimo MCP grouped entry points (query='') OR search all 550+ Kimo commands, effects & transitions."""
        return self._rpc_invoke("kimo_tools", query=str(query or ""), limit=int(limit or 15))

    def kimo_describe(self, name: str) -> dict[str, Any]:
        """Get exact argument schema & description of any Kimo MCP tool or group before calling it."""
        return self._rpc_invoke("kimo_describe", name=str(name or ""))

    def kimo_call(self, tool: str, arguments: Optional[dict[str, Any]] = None, *, observe: bool = False, **kwargs: Any) -> dict[str, Any]:
        """Invoke ANY external headless Kimo MCP command (multi-layer timeline, keyframes, easing, particles,
        color grading, VFX, titles, captions, audio mixing, frame rendering -> saved to /workspace/tmp_kimo_frame_*.png,
        and final export). All file paths stay strictly inside /workspace."""
        merged = dict(arguments or {})
        merged.update(kwargs)
        result = self._rpc_invoke("kimo_call", tool=str(tool or ""), arguments=merged)
        if observe and result.get("ok", True):
            paths = list(result.get("saved_frames") or [])
            for block in (result, result.get("data"), result.get("structured")):
                if isinstance(block, dict):
                    paths.extend(block.get(key) for key in ("image_path", "output_path", "path"))
            for path in paths:
                if (isinstance(path, str) and path.startswith("/workspace/") and ".." not in Path(path).parts
                        and Path(path).suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}):
                    result["observation"] = self._rpc_invoke("look", path=path, crop=None, label="", pin=False)
                    break
        return result

    def kimo_reset(self) -> dict[str, Any]:
        """Restart this chat's external headless Kimo MCP session cleanly (fresh empty project)."""
        return self._rpc_invoke("kimo_reset")

    # ------------------------------------------------------------------
    # Local FFmpeg Studio Helpers (run offline inside Docker container)
    # ------------------------------------------------------------------

    def _safe_ws_file(self, path: Any) -> tuple[Path, str]:
        ws_root = self._workspace_dir().resolve()
        raw = str(path or "").strip()
        if not raw or "\x00" in raw:
            raise ValueError("Empty or invalid path")
        p = Path(raw)
        if not p.is_absolute():
            cand = ws_root / p
        elif raw == "/workspace" or raw.startswith("/workspace/"):
            rel = raw[len("/workspace/"):] if raw.startswith("/workspace/") else "."
            cand = ws_root / rel
        else:
            cand = p
        allowed_roots = [ws_root]
        for extra in ("/artifacts", "/chat_workspace"):
            ep = Path(extra)
            if ep.exists():
                allowed_roots.append(ep.resolve())
        resolved = cand.resolve()
        if not any(resolved == r or resolved.is_relative_to(r) for r in allowed_roots):
            raise ValueError(f"Path escapes workspace: {path}")
        if resolved.is_relative_to(ws_root) and resolved != ws_root:
            ws_path = f"/workspace/{resolved.relative_to(ws_root).as_posix()}"
        else:
            ws_path = str(resolved)
        return resolved, ws_path

    def probe_media(self, path: Any) -> dict[str, Any]:
        """Run local ffprobe on a /workspace media file and return duration, size, codecs, fps, rotation, audio."""
        p = self._ws_resolve(path)
        if p.is_symlink():
            ws_root = self._workspace_dir().resolve()
            allowed = [ws_root, Path(tempfile.gettempdir()).resolve()]
            for extra in ("/artifacts", "/chat_workspace"):
                ep = Path(extra)
                if ep.exists():
                    allowed.append(ep.resolve())
            resolved = p.resolve()
            if not any(resolved == r or resolved.is_relative_to(r) for r in allowed):
                return {"ok": False, "error": f"Path escapes workspace: {path}"}
            p = resolved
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
        dur = round(
            float(fmt.get("duration") or (v_st or {}).get("duration") or (a_st or {}).get("duration") or 0.0),
            3,
        )
        try:
            sr = int((a_st or {}).get("sample_rate") or 0)
        except (TypeError, ValueError):
            sr = 0
        try:
            ch = int((a_st or {}).get("channels") or 0)
        except (TypeError, ValueError):
            ch = 0
        return {
            "ok": True,
            "path": str(p),
            "duration": dur,
            "duration_sec": dur,
            "width": int((v_st or {}).get("width") or 0),
            "height": int((v_st or {}).get("height") or 0),
            "fps": fps,
            "vcodec": str((v_st or {}).get("codec_name") or ""),
            "pix_fmt": str((v_st or {}).get("pix_fmt") or ""),
            "acodec": str((a_st or {}).get("codec_name") or ""),
            "sample_rate": sr,
            "channels": ch,
            "has_audio": a_st is not None,
            "rotation": rot,
            "size_bytes": int(p.stat().st_size),
        }

    @staticmethod
    def _yin_frames(mono: Any, sr: int, silence_linear: float) -> tuple[list[float], int]:
        import numpy as np

        n = int(mono.shape[0])
        tau_min = max(2, int(sr / 2000.0))
        tau_max = min(int(sr / 50.0), n // 2)
        if n < 8 or tau_max <= tau_min:
            return [], 0

        w = min(tau_max, n - tau_max)
        if w <= tau_min:
            return [], 0
        frame_len = w + tau_max
        hop = max(1, w // 2)
        n_fft = 1 << (w + frame_len - 1).bit_length()

        total_frames = 0
        voiced_f0: list[float] = []
        starts = range(0, n - frame_len + 1, hop)
        taus = np.arange(1, tau_max + 1, dtype=np.float64)

        for st in starts:
            total_frames += 1
            seg = mono[st : st + frame_len]
            if float(np.sqrt(np.mean(seg * seg))) < silence_linear:
                continue
            x0 = seg[:w]
            e0 = float(np.dot(x0, x0))
            if e0 <= 1e-18:
                continue
            sq = seg * seg
            cs = np.empty(frame_len + 1, dtype=np.float64)
            cs[0] = 0.0
            np.cumsum(sq, out=cs[1:])
            e_tau = cs[w : w + tau_max + 1] - cs[0 : tau_max + 1]
            corr = np.fft.irfft(np.conj(np.fft.rfft(x0, n=n_fft)) * np.fft.rfft(seg, n=n_fft), n=n_fft)[: tau_max + 1]
            d = np.maximum(0.0, e0 + e_tau - 2.0 * corr)

            cum = np.cumsum(d[1:])
            cmndf = np.ones(tau_max + 1, dtype=np.float64)
            np.divide(d[1:] * taus, cum, out=cmndf[1:], where=cum > 1e-18)

            cand = None
            for tau in range(tau_min, tau_max + 1):
                if cmndf[tau] < 0.15:
                    t = tau
                    while t + 1 <= tau_max and cmndf[t + 1] <= cmndf[t]:
                        t += 1
                    cand = t
                    break
            if cand is None:
                continue
            if 0 < cand < tau_max:
                y0, y1, y2 = float(d[cand - 1]), float(d[cand]), float(d[cand + 1])
                denom = y0 - 2.0 * y1 + y2
                delta = 0.5 * (y0 - y2) / denom if abs(denom) > 1e-18 else 0.0
                tau_est = float(cand) + max(-0.5, min(0.5, delta))
            else:
                tau_est = float(cand)
            if tau_est > 0:
                f0 = float(sr) / tau_est
                if 50.0 <= f0 <= 2000.0:
                    voiced_f0.append(f0)

        return voiced_f0, total_frames

    def _audio_stats_one(self, raw_path: Any, *, pitch: bool = False, include_segments: bool = False) -> dict[str, Any]:
        import numpy as np

        silence_thresh_db = -55.0
        silence_linear = 10.0 ** (silence_thresh_db / 20.0)
        resolved, ws_path = self._safe_ws_file(raw_path)

        def _empty() -> dict[str, Any]:
            return {
                "path": ws_path,
                "decoded": False,
                "duration_sec": 0.0,
                "sample_rate": 0,
                "channels": 0,
                "rms_dbfs": None,
                "peak_dbfs": None,
                "clipped_samples": 0,
                "silence": {"threshold_dbfs": silence_thresh_db, "ratio": 1.0},
                "pitch": ({"method": "yin", "median_hz": None, "voiced_fraction": 0.0} if pitch else None),
            }

        if not resolved.is_file():
            return _empty()
        info = self.probe_media(resolved)
        if not info.get("ok") or not info.get("has_audio"):
            return _empty()
        sr = int(info.get("sample_rate") or 0)
        ch = int(info.get("channels") or 0)
        if sr <= 0 or ch <= 0:
            return _empty()

        ff = shutil.which("ffmpeg") or "/usr/bin/ffmpeg"
        # Decode the entire first audio stream. Fixed-size blocks bound RAM even
        # for high-rate multichannel sources and leave no unreported time cutoff.
        cmd = [ff, "-nostdin", "-hide_banner", "-loglevel", "error", "-i", str(resolved),
               "-map", "0:a:0", "-f", "f32le", "-acodec", "pcm_f32le", "pipe:1"]
        win = max(1, round(sr * 0.02))
        n_frames = silent_frames = clipped = pitch_frames = 0
        non_silent_segments = 0
        in_sound = False
        energy = peak = 0.0
        voiced = []
        with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
            try:
                while chunk := proc.stdout.read(4 * ch * win * 100):
                    if len(chunk) % (4 * ch):
                        return _empty()
                    pcm = np.frombuffer(chunk, dtype="<f4").reshape(-1, ch)
                    if not np.isfinite(pcm).all():
                        return _empty()
                    n_frames += len(pcm)
                    absolute = np.abs(pcm)
                    peak = max(peak, float(absolute.max()))
                    clipped += int(np.count_nonzero(absolute >= 0.9999))
                    squares = np.square(pcm, dtype=np.float64)
                    energy += float(squares.sum())
                    full = len(pcm) // win * win
                    blocks = squares[:full].reshape(-1, win * ch)
                    blk_silent = blocks.mean(axis=1) < silence_linear**2
                    silent_frames += int(np.count_nonzero(blk_silent)) * win
                    for is_sil in blk_silent:
                        if not is_sil and not in_sound:
                            non_silent_segments += 1
                            in_sound = True
                        elif is_sil and in_sound:
                            in_sound = False
                    if full < len(pcm):
                        tail_sil = bool(squares[full:].mean() < silence_linear**2)
                        if tail_sil:
                            silent_frames += len(pcm) - full
                            in_sound = False
                        elif not in_sound:
                            non_silent_segments += 1
                            in_sound = True
                    if pitch:
                        values, count = self._yin_frames(pcm.mean(axis=1, dtype=np.float64), sr, silence_linear)
                        voiced.extend(values)
                        pitch_frames += count
                if proc.wait() or not n_frames:
                    return _empty()
            finally:
                if proc.poll() is None:
                    proc.kill()
        dur_sec = round(n_frames / sr, 4)
        rms = math.sqrt(energy / (n_frames * ch))
        rms_db = round(20.0 * math.log10(rms), 2) if rms > 1e-12 else None
        peak_db = round(20.0 * math.log10(peak), 2) if peak > 1e-12 else None
        silence_ratio = round(silent_frames / n_frames, 4)
        pitch_info = None
        if pitch:
            fraction = round(len(voiced) / pitch_frames, 4) if pitch_frames else 0.0
            pitch_info = dict(method="yin", voiced_fraction=fraction,
                              median_hz=round(float(np.median(voiced)), 2) if fraction >= 0.08 else None)

        sil_out: dict[str, Any] = {"threshold_dbfs": silence_thresh_db, "ratio": silence_ratio}
        if include_segments:
            sil_out["non_silent_segments"] = non_silent_segments
        return {
            "path": ws_path,
            "decoded": True,
            "duration_sec": dur_sec,
            "sample_rate": sr,
            "channels": ch,
            "rms_dbfs": rms_db,
            "peak_dbfs": peak_db,
            "clipped_samples": clipped,
            "silence": sil_out,
            "pitch": pitch_info,
        }

    def audio_stats(self, paths: str | Path | Sequence[Any], pitch: bool = False) -> dict[str, Any] | list[dict[str, Any]]:
        """Measure deterministic physical audio metrics (duration_sec, sample_rate, channels,
        rms_dbfs, peak_dbfs, clipped_samples, silence ratio at -55 dBFS, and optional YIN pitch)
        for one path or a sequence of /workspace paths."""
        if isinstance(paths, (str, os.PathLike)):
            return self._audio_stats_one(paths, pitch=bool(pitch))
        items = list(paths or [])
        return [self._audio_stats_one(p, pitch=bool(pitch)) for p in items]

    @staticmethod
    def _mp4_has_faststart(path: Path) -> bool:
        """Fast physical check whether MP4/MOV puts 'moov' atom before 'mdat' (streaming-ready)."""
        try:
            with path.open("rb") as fh:
                head = fh.read(262144)
            moov_i = head.find(b"moov")
            mdat_i = head.find(b"mdat")
            if moov_i >= 0 and (mdat_i < 0 or moov_i < mdat_i):
                return True
            return False
        except OSError:
            return False

    def verify_deliverable(
        self,
        paths: str | Path | Sequence[Any],
        *,
        pitch: bool = False,
        observe: bool = False,
    ) -> dict[str, Any]:
        """Instant physical verification (<30ms, zero LLM calls) of one or more /workspace deliverables.

        Returns objective facts for audio (duration, rms/peak dBFS, clipping, silence ratio, non-silent segments,
        optional YIN pitch, inline readiness), images (dimensions, blank/flat check, edge content ratio, optional
        native vision observe=True), videos (codecs, pix_fmt, MP4 faststart), ZIP archives (CRC, empty/tmp entries),
        and Python/text files (syntax check, byte size).
        """
        import ast as _ast
        import zipfile as _zipfile

        raw_list = [paths] if isinstance(paths, (str, os.PathLike)) else list(paths or [])
        if not raw_list:
            return {"ok": False, "count": 0, "passed": 0, "failed": 0, "all_inline_ready": False, "items": []}

        audio_exts = {".ogg", ".mp3", ".m4a", ".wav", ".flac", ".aac", ".opus"}
        img_exts = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tiff"}
        vid_exts = {".mp4", ".webm", ".mov", ".mkv", ".avi", ".m4v", ".gif"}
        preview_exts = {".html", ".htm", ".svg", ".pdf"}
        inline_ready_kinds = {"photo", "audio_player", "voice_or_audio", "streaming_video", "gif"}

        items: list[dict[str, Any]] = []
        for raw_p in raw_list:
            try:
                resolved, ws_path = self._safe_ws_file(raw_p)
            except ValueError as ve:
                items.append({"path": str(raw_p), "exists": False, "ok": False, "kind": "invalid", "error": str(ve)})
                continue
            if not resolved.is_file():
                items.append({"path": ws_path, "exists": False, "ok": False, "kind": "missing", "error": "file_not_found"})
                continue

            ext = resolved.suffix.lower()
            size_b = int(resolved.stat().st_size)

            if ext in audio_exts:
                info = self.probe_media(resolved)
                st = self._audio_stats_one(resolved, pitch=bool(pitch), include_segments=True)
                acodec = str(info.get("acodec") or "").lower()
                if ext in (".mp3", ".m4a"):
                    tg_inline = "audio_player"
                elif ext in (".ogg", ".opus") and acodec in ("opus", "libopus", "vorbis"):
                    tg_inline = "voice_or_audio"
                else:
                    tg_inline = "raw_audio_transcode_for_playlist"
                sil_info = st.get("silence") or {}
                sil_ratio = float(sil_info.get("ratio", 1.0))
                dur_s = float(st.get("duration_sec") or 0.0)
                ok_a = bool(st.get("decoded") and dur_s > 0.05 and sil_ratio < 0.995)
                items.append({
                    "path": ws_path,
                    "exists": True,
                    "kind": "audio",
                    "ext": ext,
                    "bytes": size_b,
                    "ok": ok_a,
                    "acodec": acodec,
                    "duration_sec": dur_s,
                    "sample_rate": int(st.get("sample_rate") or 0),
                    "channels": int(st.get("channels") or 0),
                    "rms_dbfs": st.get("rms_dbfs"),
                    "peak_dbfs": st.get("peak_dbfs"),
                    "clipped_samples": int(st.get("clipped_samples") or 0),
                    "silence_ratio": sil_ratio,
                    "speech_segments": int(sil_info.get("non_silent_segments") or 0),
                    "pitch": st.get("pitch"),
                    "telegram_inline": tg_inline,
                })
                continue

            if ext in img_exts:
                from PIL import Image as _PILImage, ImageFilter as _PILFilter, ImageStat as _PILStat
                import numpy as _np

                try:
                    with _PILImage.open(resolved) as im:
                        w, h = im.size
                        mode = str(im.mode)
                        fmt = str(im.format or ext.lstrip(".").upper())
                        gray = im.convert("L")
                        st_l = _PILStat.Stat(gray)
                        luma_mean = round(float(st_l.mean[0]), 2)
                        luma_std = round(float(st_l.stddev[0]), 2)
                        small = gray.copy()
                        small.thumbnail((256, 256))
                        edges = _np.asarray(small.filter(_PILFilter.FIND_EDGES), dtype=_np.uint8)
                        edge_ratio = round(float(_np.mean(edges > 16)), 4) if edges.size else 0.0
                    is_blank = bool(luma_std < 2.0)
                    rec_i: dict[str, Any] = {
                        "path": ws_path,
                        "exists": True,
                        "kind": "image",
                        "ext": ext,
                        "bytes": size_b,
                        "ok": bool(w > 0 and h > 0 and not is_blank),
                        "width": int(w),
                        "height": int(h),
                        "mode": mode,
                        "format": fmt,
                        "luma_mean": luma_mean,
                        "luma_std": luma_std,
                        "is_blank_or_flat": is_blank,
                        "edge_content_ratio": edge_ratio,
                        "telegram_inline": "photo",
                    }
                    if observe:
                        try:
                            rec_i["observation"] = self._rpc_invoke("look", path=ws_path, crop=None, label="", pin=False)
                        except Exception as exc_obs:
                            rec_i["observe_error"] = str(exc_obs)[:160]
                    items.append(rec_i)
                except Exception as exc_im:
                    items.append({"path": ws_path, "exists": True, "kind": "image", "ext": ext, "bytes": size_b, "ok": False, "error": str(exc_im)[:200]})
                continue

            if ext in vid_exts:
                info = self.probe_media(resolved)
                vcodec = str(info.get("vcodec") or "").lower()
                acodec = str(info.get("acodec") or "").lower()
                pix_fmt = str(info.get("pix_fmt") or "").lower()
                w = int(info.get("width") or 0)
                h = int(info.get("height") or 0)
                dur_s = float(info.get("duration") or 0.0)
                faststart = self._mp4_has_faststart(resolved) if ext in (".mp4", ".mov", ".m4v") else None
                if ext == ".gif":
                    tg_inline = "gif"
                elif ext == ".mp4" and vcodec in ("h264", "hevc") and pix_fmt.startswith("yuv420p") and bool(faststart):
                    tg_inline = "streaming_video"
                else:
                    tg_inline = "needs_h264_faststart"
                ok_v = bool(info.get("ok") and dur_s > 0.05 and w > 0 and h > 0)
                items.append({
                    "path": ws_path,
                    "exists": True,
                    "kind": "video",
                    "ext": ext,
                    "bytes": size_b,
                    "ok": ok_v,
                    "width": w,
                    "height": h,
                    "duration_sec": dur_s,
                    "fps": float(info.get("fps") or 0.0),
                    "vcodec": vcodec,
                    "acodec": acodec,
                    "pix_fmt": pix_fmt,
                    "has_audio": bool(info.get("has_audio")),
                    "faststart": faststart,
                    "telegram_inline": tg_inline,
                })
                continue

            if ext == ".zip":
                try:
                    with _zipfile.ZipFile(resolved, "r") as zf:
                        bad_m = zf.testzip()
                        infos = [zi for zi in zf.infolist() if not zi.is_dir()]
                        empty_c = sum(1 for zi in infos if zi.file_size == 0)
                        tmp_c = sum(1 for zi in infos if Path(zi.filename).name.startswith(("tmp_", ".")) or zi.filename.endswith(".tmp"))
                    items.append({
                        "path": ws_path,
                        "exists": True,
                        "kind": "zip",
                        "ext": ext,
                        "bytes": size_b,
                        "ok": bool(bad_m is None and len(infos) > 0),
                        "valid_zip": bad_m is None,
                        "corrupt_member": bad_m,
                        "entries_count": len(infos),
                        "empty_entries": empty_c,
                        "tmp_entries": tmp_c,
                        "telegram_inline": "opaque_archive",
                    })
                except Exception as exc_z:
                    items.append({"path": ws_path, "exists": True, "kind": "zip", "ext": ext, "bytes": size_b, "ok": False, "error": str(exc_z)[:200], "telegram_inline": "opaque_archive"})
                continue

            rec_o: dict[str, Any] = {
                "path": ws_path,
                "exists": True,
                "kind": "code" if ext == ".py" else ("document_previewable" if ext in preview_exts else "file"),
                "ext": ext,
                "bytes": size_b,
                "ok": size_b > 0,
                "telegram_inline": "needs_render_preview" if ext in preview_exts else "document",
            }
            if ext == ".py":
                try:
                    _ast.parse(resolved.read_text(encoding="utf-8", errors="replace"), filename=resolved.name)
                    rec_o["syntax_ok"] = True
                except SyntaxError as se:
                    rec_o["syntax_ok"] = False
                    rec_o["syntax_error"] = f"{se.msg} (line {se.lineno})"
                    rec_o["ok"] = False
            items.append(rec_o)

        passed = sum(1 for it in items if it.get("ok"))
        all_inline = bool(items) and all(it.get("telegram_inline") in inline_ready_kinds for it in items)
        return {
            "ok": passed == len(items),
            "count": len(items),
            "passed": passed,
            "failed": len(items) - passed,
            "all_inline_ready": all_inline,
            "items": items,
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
        observe: bool = False,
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
                if contact_sheet or observe:
                    with _PILImage.open(fp_f) as im:
                        rgb = im.convert("RGB")
                        rgb.thumbnail((420, 420), _PILImage.Resampling.LANCZOS)
                        tiles.append((ts, rgb.copy()))

        sheet_path = ""
        if tiles and (contact_sheet or len(tiles) > 1):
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
        result = {"ok": bool(frames), "dir": str(od), "frames": frames, "contact_sheet": sheet_path}
        if observe and frames:
            obs_path = sheet_path if len(frames) > 1 else frames[0]["path"]
            result["observation"] = self._rpc_invoke("look", path=obs_path, crop=None, label="", pin=False)
        return result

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

    # ------------------------------------------------------------------
    # v11.5 Beat-Synced Music & Epic VFX Edit Engine (NumPy/OpenCV + FFmpeg)
    # ------------------------------------------------------------------

    def detect_beats(
        self,
        audio_path: Any,
        start_sec: float = 0.0,
        end_sec: float = 0.0,
        min_gap: float = 0.34,
        sensitivity: float = 1.35,
    ) -> dict[str, Any]:
        """Analyze a music track locally via ffmpeg PCM + NumPy spectral flux & bass envelope.
        Returns estimated BPM, exact `drop_sec` (biggest bass-drop/energy surge), `beats`,
        `strong_beats`, and ready-to-use `suggested_cuts` [(t0, t1), ...] for beat-synced edits."""
        import numpy as np

        p = self._ws_resolve(audio_path)
        if not p.is_file():
            return {"ok": False, "error": f"Аудиофайл не найден: {p}"}
        sr = 22050
        s0 = max(0.0, float(start_sec or 0.0))
        e0 = max(0.0, float(end_sec or 0.0))
        ff = shutil.which("ffmpeg") or "/usr/bin/ffmpeg"
        cmd = [ff, "-nostdin", "-hide_banner", "-loglevel", "error"]
        if s0 > 0.01:
            cmd += ["-ss", f"{s0:.3f}"]
        cmd += ["-i", str(p)]
        if e0 > s0 + 0.1:
            cmd += ["-t", f"{min(180.0, e0 - s0):.3f}"]
        else:
            cmd += ["-t", "180.0"]
        cmd += ["-vn", "-ac", "1", "-ar", str(sr), "-f", "f32le", "pipe:1"]
        r = subprocess.run(cmd, capture_output=True, timeout=45)
        if r.returncode != 0 or len(r.stdout) < 4096:
            return {"ok": False, "error": f"Не удалось декодировать аудио для detect_beats: {(r.stderr or b'').decode('utf-8', 'ignore')[-200:]}"}

        wav = np.frombuffer(r.stdout, dtype=np.float32)
        dur = round(len(wav) / float(sr), 2)
        win, hop = 1024, 512
        if len(wav) < win * 4:
            return {"ok": False, "error": "Слишком короткий аудиофайл (<0.2с)."}

        n_frames = 1 + (len(wav) - win) // hop
        idx = np.arange(win)[None, :] + (np.arange(n_frames) * hop)[:, None]
        frames = wav[idx] * np.hanning(win)[None, :]
        spec = np.abs(np.fft.rfft(frames, axis=1))
        freqs = np.fft.rfftfreq(win, d=1.0 / sr)
        bass_mask = (freqs >= 30.0) & (freqs <= 210.0)

        # Weighted onset strength (emphasize bass + low-mid punch for TikTok/dubstep/phonk edits)
        diff = np.maximum(0.0, spec[1:] - spec[:-1])
        flux = np.concatenate(([0.0], diff.mean(axis=1) + 1.8 * diff[:, bass_mask].mean(axis=1)))
        bass_env = spec[:, bass_mask].mean(axis=1)
        rms_env = np.sqrt((frames ** 2).mean(axis=1) + 1e-12)
        times = (np.arange(n_frames) * hop) / float(sr) + s0

        # Smooth local baseline for adaptive peak picking
        k_rad = max(3, int(round(0.35 * sr / hop)))
        kernel = np.ones(2 * k_rad + 1, dtype=np.float32) / float(2 * k_rad + 1)
        local_mean = np.convolve(flux, kernel, mode="same")
        sens = max(1.05, min(3.0, float(sensitivity or 1.35)))
        gap_frames = max(2, int(round(max(0.15, float(min_gap or 0.34)) * sr / hop)))

        peaks: list[tuple[float, float]] = []
        last_i = -gap_frames
        glob_floor = float(np.percentile(flux, 55))
        for i in range(1, n_frames - 1):
            if i - last_i < gap_frames:
                continue
            v = float(flux[i])
            if v >= float(flux[i - 1]) and v >= float(flux[i + 1]) and v > max(glob_floor, float(local_mean[i]) * sens):
                peaks.append((round(float(times[i]), 3), round(v, 4)))
                last_i = i

        # Detect biggest bass-drop surge (1.0s post energy vs 1.5s pre energy)
        pre_n = max(4, int(round(1.5 * sr / hop)))
        post_n = max(4, int(round(0.9 * sr / hop)))
        energy = 0.65 * (bass_env / (float(np.max(bass_env)) + 1e-6)) + 0.35 * (rms_env / (float(np.max(rms_env)) + 1e-6))
        best_drop_i = 0
        best_drop_score = -1.0
        for i in range(pre_n, max(pre_n + 1, n_frames - post_n)):
            pre_e = float(energy[i - pre_n : i].mean())
            post_e = float(energy[i : i + post_n].mean())
            surge = (post_e - pre_e) * (post_e / (pre_e + 0.08))
            if surge > best_drop_score:
                best_drop_score = surge
                best_drop_i = i
        drop_sec = round(float(times[best_drop_i]), 2) if best_drop_i > 0 else round(s0 + dur * 0.35, 2)

        beat_ts = [t for t, _ in peaks]
        strong_sorted = sorted(peaks, key=lambda x: -x[1])[: min(16, max(6, len(peaks) // 2))]
        strong_ts = sorted(t for t, _ in strong_sorted)

        # Estimate BPM from median inter-beat interval
        bpm = 120.0
        if len(beat_ts) >= 3:
            iois = np.diff(np.array(beat_ts, dtype=np.float64))
            iois = iois[(iois >= 0.22) & (iois <= 1.8)]
            if len(iois) >= 2:
                est = 60.0 / float(np.median(iois))
                while est < 72.0:
                    est *= 2.0
                while est > 175.0:
                    est /= 2.0
                bpm = round(est, 1)

        # Build clean suggested beat-synced cut windows (0.6s..2.8s each)
        cuts: list[tuple[float, float]] = []
        anchor = s0
        end_lim = s0 + dur
        for bt in strong_ts:
            if bt - anchor >= 0.55:
                cuts.append((round(anchor, 2), round(bt, 2)))
                anchor = bt
            if len(cuts) >= 12:
                break
        if end_lim - anchor >= 0.4 and len(cuts) < 12:
            cuts.append((round(anchor, 2), round(end_lim, 2)))

        return {
            "ok": True,
            "path": str(p),
            "duration": dur,
            "bpm": bpm,
            "drop_sec": drop_sec,
            "beats": beat_ts[:80],
            "strong_beats": strong_ts[:24],
            "suggested_cuts": cuts,
        }

    @staticmethod
    def _apply_edit_color_grade(frame_rgb: Any, grade: str) -> Any:
        """Fast vectorized NumPy cinematic color grading on uint8 RGB frame."""
        import numpy as np

        g = str(grade or "none").strip().lower()
        if not g or g == "none":
            return frame_rgb
        arr = frame_rgb.astype(np.float32) / 255.0
        if g == "yandere_crimson":
            # Deep crushed blacks, desaturated mids, blood-crimson glow
            arr = np.clip((arr - 0.5) * 1.28 + 0.46, 0.0, 1.0)
            lum = 0.299 * arr[:, :, 0] + 0.587 * arr[:, :, 1] + 0.114 * arr[:, :, 2]
            arr = arr * 0.62 + lum[:, :, None] * 0.38
            arr[:, :, 0] = np.clip(arr[:, :, 0] * 1.26 + 0.04, 0.0, 1.0)
            arr[:, :, 1] = np.clip(arr[:, :, 1] * 0.72, 0.0, 1.0)
            arr[:, :, 2] = np.clip(arr[:, :, 2] * 0.78, 0.0, 1.0)
        elif g == "bw_crimson":
            # High-contrast B&W noir preserving/popping crimson reds (Sin City / yandere manga style)
            lum = 0.299 * arr[:, :, 0] + 0.587 * arr[:, :, 1] + 0.114 * arr[:, :, 2]
            lum_c = np.clip((lum - 0.5) * 1.45 + 0.48, 0.0, 1.0)
            redness = np.clip((arr[:, :, 0] - np.maximum(arr[:, :, 1], arr[:, :, 2])) * 3.2, 0.0, 1.0)
            out = np.stack([lum_c, lum_c, lum_c], axis=-1)
            out[:, :, 0] = np.clip(out[:, :, 0] * (1.0 - redness) + np.minimum(1.0, arr[:, :, 0] * 1.35) * redness, 0.0, 1.0)
            out[:, :, 1] = np.clip(out[:, :, 1] * (1.0 - redness * 0.85), 0.0, 1.0)
            out[:, :, 2] = np.clip(out[:, :, 2] * (1.0 - redness * 0.85), 0.0, 1.0)
            arr = out
        elif g == "dark_anime":
            arr = np.clip((arr - 0.5) * 1.25 + 0.47, 0.0, 1.0)
            arr[:, :, 2] = np.clip(arr[:, :, 2] * 1.07 + 0.015, 0.0, 1.0)
        elif g == "cyber_neon":
            arr = np.clip((arr - 0.5) * 1.30 + 0.48, 0.0, 1.0)
            arr[:, :, 0] = np.clip(arr[:, :, 0] * 1.12, 0.0, 1.0)
            arr[:, :, 1] = np.clip(arr[:, :, 1] * 0.90, 0.0, 1.0)
            arr[:, :, 2] = np.clip(arr[:, :, 2] * 1.22 + 0.04, 0.0, 1.0)
        elif g == "warm_vintage":
            arr = np.clip((arr - 0.5) * 1.12 + 0.50, 0.0, 1.0)
            arr[:, :, 0] = np.clip(arr[:, :, 0] * 1.12 + 0.03, 0.0, 1.0)
            arr[:, :, 1] = np.clip(arr[:, :, 1] * 1.03 + 0.01, 0.0, 1.0)
            arr[:, :, 2] = np.clip(arr[:, :, 2] * 0.84, 0.0, 1.0)
        return (arr * 255.0).astype(np.uint8)

    def _render_kinetic_text_rgba(
        self, width: int, height: int, text: str, *, pos: str = "center", color: str = "white", font_size: int = 0
    ) -> Any:
        from PIL import Image as _PILImage, ImageDraw as _PILDraw, ImageFont as _PILFont

        canvas = _PILImage.new("RGBA", (width, height), (0, 0, 0, 0))
        txt = str(text or "").strip()
        if not txt:
            return canvas
        draw = _PILDraw.Draw(canvas)
        fp_font = self._find_bold_font()
        fs = int(font_size) if int(font_size or 0) > 0 else max(38, min(86, int(width / 9.5)))
        font = _PILFont.truetype(fp_font, fs) if fp_font else _PILFont.load_default()
        sw = max(4, fs // 7)
        max_w = int(width * 0.88)

        lines: list[str] = []
        for raw_ln in txt.splitlines():
            words = raw_ln.strip().split()
            if not words:
                continue
            cur = words[0]
            for wd in words[1:]:
                cand = f"{cur} {wd}"
                bb = draw.textbbox((0, 0), cand, font=font, stroke_width=sw)
                if (bb[2] - bb[0]) <= max_w:
                    cur = cand
                else:
                    lines.append(cur)
                    cur = wd
            lines.append(cur)
        if not lines:
            return canvas

        c_low = str(color or "white").strip().lower()
        fill_rgba = (235, 28, 52, 255) if c_low in ("crimson", "red") else ((255, 224, 90, 255) if c_low == "gold" else (255, 255, 255, 255))
        stroke_rgba = (8, 0, 4, 250)
        line_h = int(fs * 1.15)
        total_h = line_h * len(lines)
        p_low = str(pos or "center").strip().lower()
        if p_low == "top":
            y = int(height * 0.11)
        elif p_low == "bottom":
            y = max(int(height * 0.12), int(height * 0.82) - total_h)
        else:
            y = (height - total_h) // 2

        for ln in lines:
            bb = draw.textbbox((0, 0), ln, font=font, stroke_width=sw)
            x = (width - (bb[2] - bb[0])) // 2
            # Soft shadow offset for punchy TikTok readability
            draw.text((x + 4, y + 6), ln, font=font, fill=(0, 0, 0, 175), stroke_width=sw, stroke_fill=(0, 0, 0, 175))
            draw.text((x, y), ln, font=font, fill=fill_rgba, stroke_width=sw, stroke_fill=stroke_rgba)
            y += line_h
        return canvas

    def make_edit_clip(
        self,
        src: Any,
        dst: Any,
        duration: float = 2.0,
        width: int = 720,
        height: int = 1280,
        fps: int = 30,
        motion: str = "zoom_punch",
        color_grade: str = "none",
        flash_in: bool = True,
        flash_color: str = "white",
        rgb_split: bool = True,
        vignette: bool = True,
        letterbox: bool = False,
        start_sec: float = 0.0,
        text: str = "",
        text_pos: str = "center",
        text_color: str = "white",
        font_size: int = 0,
    ) -> dict[str, Any]:
        """Render a dynamic beat-synced TikTok/AMV clip (from EITHER still image OR video!) with
        smooth 30fps velocity motion (`zoom_punch`|`shake_hit`|`whip_pan_left`|`whip_pan_right`|
        `dramatic_push`|`slow_zoom_out`|`pulse_beat`), cinematic color grade (`yandere_crimson`|
        `bw_crimson`|`dark_anime`|`cyber_neon`|`warm_vintage`), white/crimson flash-in, RGB chromatic
        aberration impact, vignette, and kinetic bold text slam."""
        import math
        import numpy as np
        from PIL import Image as _PILImage

        try:
            import cv2 as _cv2
        except ImportError:
            _cv2 = None

        s_p, d_p = self._ws_resolve(src), self._ws_resolve(dst)
        if not s_p.is_file():
            return {"ok": False, "error": f"Исходник не найден: {s_p}"}

        dur = max(0.25, min(20.0, float(duration or 2.0)))
        w = max(128, int(width or 720) // 2 * 2)
        h = max(128, int(height or 1280) // 2 * 2)
        f = max(15, min(60, int(fps or 30)))
        n_frames = max(6, int(round(dur * f)))
        mot = str(motion or "zoom_punch").strip().lower()
        fc_low = str(flash_color or "white").strip().lower()
        is_video_src = s_p.suffix.lower() in (".mp4", ".mkv", ".webm", ".mov", ".m4v", ".avi", ".gif")

        # Prepare overscanned RGB source frame(s)
        ow, oh = int(round(w * 1.40)) // 2 * 2, int(round(h * 1.40)) // 2 * 2

        def _cover_resize_rgb(rgb_arr: Any) -> Any:
            ih, iw = rgb_arr.shape[:2]
            scale = max(ow / float(max(1, iw)), oh / float(max(1, ih)))
            nw, nh = max(ow, int(round(iw * scale))), max(oh, int(round(ih * scale)))
            if _cv2 is not None:
                res = _cv2.resize(rgb_arr, (nw, nh), interpolation=_cv2.INTER_AREA if scale < 1.0 else _cv2.INTER_LINEAR)
            else:
                res = np.asarray(_PILImage.fromarray(rgb_arr).resize((nw, nh), _PILImage.Resampling.LANCZOS))
            x0, y0 = max(0, (nw - ow) // 2), max(0, (nh - oh) // 2)
            return np.ascontiguousarray(res[y0 : y0 + oh, x0 : x0 + ow])

        base_still = None
        vid_frames: list[Any] = []
        if is_video_src:
            if _cv2 is not None:
                cap = _cv2.VideoCapture(str(s_p))
                if float(start_sec or 0.0) > 0.02:
                    cap.set(_cv2.CAP_PROP_POS_MSEC, float(start_sec) * 1000.0)
                src_fps = float(cap.get(_cv2.CAP_PROP_FPS) or f)
                if src_fps <= 1.0 or src_fps > 120.0:
                    src_fps = float(f)
                max_read = min(max(n_frames + 10, int(dur * src_fps) + 5), 450)
                for _ in range(max_read):
                    ok_r, fr_bgr = cap.read()
                    if not ok_r or fr_bgr is None:
                        break
                    vid_frames.append(_cover_resize_rgb(_cv2.cvtColor(fr_bgr, _cv2.COLOR_BGR2RGB)))
                cap.release()
            if not vid_frames:
                # Fallback: decode via ffmpeg rawvideo
                ff_b = shutil.which("ffmpeg") or "/usr/bin/ffmpeg"
                dc = [ff_b, "-nostdin", "-hide_banner", "-loglevel", "error"]
                if float(start_sec or 0.0) > 0.02:
                    dc += ["-ss", f"{float(start_sec):.3f}"]
                dc += [
                    "-i", str(s_p), "-t", f"{dur:.3f}",
                    "-vf", f"scale={ow}:{oh}:force_original_aspect_ratio=increase,crop={ow}:{oh},fps={f}",
                    "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1",
                ]
                rr_d = subprocess.run(dc, capture_output=True, timeout=45)
                fb_sz = ow * oh * 3
                if rr_d.returncode == 0 and len(rr_d.stdout) >= fb_sz:
                    cnt = len(rr_d.stdout) // fb_sz
                    arr_all = np.frombuffer(rr_d.stdout[: cnt * fb_sz], dtype=np.uint8).reshape((cnt, oh, ow, 3))
                    vid_frames = [arr_all[k] for k in range(cnt)]
            if not vid_frames:
                return {"ok": False, "error": f"Не удалось прочитать кадры видео: {s_p.name}"}
        else:
            with _PILImage.open(s_p) as im:
                base_still = _cover_resize_rgb(np.asarray(im.convert("RGB")))
                if color_grade and str(color_grade).lower() != "none":
                    base_still = self._apply_edit_color_grade(base_still, color_grade)

        # Precompute vignette mask once (float32 0.35..1.0)
        vig_mask = None
        if vignette:
            yy = np.linspace(-1.0, 1.0, h, dtype=np.float32)[:, None]
            xx = np.linspace(-1.0, 1.0, w, dtype=np.float32)[None, :]
            rad = np.sqrt(xx * xx + yy * yy)
            vig_mask = np.clip(1.0 - 0.58 * np.maximum(0.0, rad - 0.42) ** 1.6, 0.28, 1.0)[:, :, None]

        # Pre-render kinetic bold text overlay once
        txt_rgba = None
        if str(text or "").strip():
            txt_rgba = np.asarray(
                self._render_kinetic_text_rgba(w, h, str(text), pos=text_pos, color=text_color, font_size=font_size)
            )

        ff = shutil.which("ffmpeg") or "/usr/bin/ffmpeg"
        cmd = [
            "nice", "-n", "10", ff, "-nostdin", "-hide_banner", "-loglevel", "warning", "-y",
            "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{w}x{h}", "-r", str(f), "-i", "pipe:0",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-pix_fmt", "yuv420p",
            "-threads", "2", str(d_p),
        ]
        t0 = time.monotonic()
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        assert proc.stdin is not None
        bar_h = int(h * 0.075) if letterbox else 0

        try:
            for i in range(n_frames):
                t = i / float(max(1, n_frames - 1))
                age = i / float(f)
                if base_still is not None:
                    src_rgb = base_still
                else:
                    fi = int(round(t * max(0, len(vid_frames) - 1))) % len(vid_frames)
                    src_rgb = vid_frames[fi]
                    if color_grade and str(color_grade).lower() != "none":
                        src_rgb = self._apply_edit_color_grade(src_rgb, color_grade)

                # Smooth velocity motion curves (zoom, dx, dy, angle)
                zoom, dx, dy, angle = 1.06, 0.0, 0.0, 0.0
                if mot == "zoom_punch":
                    zoom = 1.04 + 0.30 * math.exp(-7.5 * age)
                    dx = 11.0 * math.exp(-10.0 * age) * math.sin(42.0 * age)
                    dy = 7.0 * math.exp(-10.0 * age) * math.cos(37.0 * age)
                elif mot == "shake_hit":
                    zoom = 1.12 + 0.16 * math.exp(-5.5 * age)
                    dx = 24.0 * math.exp(-6.5 * age) * math.sin(54.0 * age)
                    dy = 16.0 * math.exp(-6.5 * age) * math.cos(47.0 * age)
                    angle = 2.8 * math.exp(-7.0 * age) * math.sin(44.0 * age)
                elif mot in ("whip_pan_left", "whip_pan_right"):
                    sgn = -1.0 if mot == "whip_pan_left" else 1.0
                    u = max(0.0, 1.0 - min(1.0, age / 0.24))
                    dx = sgn * (0.24 * w) * (u ** 3)
                    zoom = 1.06 + 0.08 * t
                elif mot == "dramatic_push":
                    zoom = 1.00 + 0.24 * (t ** 1.35)
                elif mot == "slow_zoom_out":
                    zoom = 1.26 - 0.24 * (1.0 - (1.0 - t) ** 2)
                elif mot == "pulse_beat":
                    zoom = 1.05 + 0.11 * (max(0.0, math.sin(2.0 * math.pi * age * 2.0)) ** 4)

                # Warp from overscanned (ow, oh) into target (w, h)
                if _cv2 is not None:
                    M = _cv2.getRotationMatrix2D((ow / 2.0, oh / 2.0), angle, zoom)
                    M[0, 2] += (w / 2.0 - ow / 2.0) + dx
                    M[1, 2] += (h / 2.0 - oh / 2.0) + dy
                    frame = _cv2.warpAffine(
                        src_rgb, M, (w, h), flags=_cv2.INTER_LINEAR, borderMode=_cv2.BORDER_REFLECT_101
                    )
                    if mot in ("whip_pan_left", "whip_pan_right") and age < 0.14:
                        k_blur = max(3, int(round(19 * (1.0 - age / 0.14))) | 1)
                        frame = _cv2.blur(frame, (k_blur, 1))
                else:
                    cw, ch = max(32, int(round(w / zoom))), max(32, int(round(h / zoom)))
                    cx, cy = int(round(ow / 2.0 - dx)), int(round(oh / 2.0 - dy))
                    x0 = max(0, min(ow - cw, cx - cw // 2))
                    y0 = max(0, min(oh - ch, cy - ch // 2))
                    crop = _PILImage.fromarray(src_rgb[y0 : y0 + ch, x0 : x0 + cw])
                    frame = np.asarray(crop.resize((w, h), _PILImage.Resampling.BILINEAR)).copy()

                # RGB chromatic aberration pulse on beat impact (first ~0.18s)
                if rgb_split and age < 0.18:
                    sh = int(round(14.0 * math.exp(-13.0 * age)))
                    if sh >= 2:
                        fr_c = frame.copy()
                        fr_c[:, sh:, 0] = frame[:, :-sh, 0]
                        fr_c[:, :-sh, 2] = frame[:, sh:, 2]
                        frame = fr_c

                # Vignette
                if vig_mask is not None:
                    frame = (frame.astype(np.float32) * vig_mask).astype(np.uint8)

                # Flash-in (white / crimson / black fade)
                if flash_in and age < 0.20:
                    alpha = math.exp(-15.0 * age) * 0.88
                    if fc_low in ("crimson", "red"):
                        fc_vec = np.array([235.0, 18.0, 42.0], dtype=np.float32)
                    elif fc_low == "black":
                        fc_vec = np.array([0.0, 0.0, 0.0], dtype=np.float32)
                    else:
                        fc_vec = np.array([255.0, 255.0, 255.0], dtype=np.float32)
                    frame = np.clip(frame.astype(np.float32) * (1.0 - alpha) + fc_vec * alpha, 0.0, 255.0).astype(np.uint8)

                # Letterbox cinema bars
                if bar_h > 0:
                    frame[:bar_h, :] = 0
                    frame[-bar_h:, :] = 0

                # Kinetic text slam (1.20x -> 1.00x snap on first 4 frames)
                if txt_rgba is not None:
                    ov = txt_rgba
                    if i < 4 and _cv2 is not None:
                        sc = 1.0 + 0.22 * ((4 - i) / 4.0) ** 2
                        Mt = _cv2.getRotationMatrix2D((w / 2.0, h / 2.0), 0.0, sc)
                        ov = _cv2.warpAffine(txt_rgba, Mt, (w, h), flags=_cv2.INTER_LINEAR, borderMode=_cv2.BORDER_CONSTANT, borderValue=(0, 0, 0, 0))
                    a_ch = ov[:, :, 3:4].astype(np.float32) / 255.0
                    frame = (frame.astype(np.float32) * (1.0 - a_ch) + ov[:, :, :3].astype(np.float32) * a_ch).astype(np.uint8)

                proc.stdin.write(frame.tobytes())
        finally:
            try:
                proc.stdin.close()
            except Exception:
                pass
        err_b = proc.stderr.read() if proc.stderr else b""
        rc = proc.wait(timeout=120)
        return {
            "ok": rc == 0 and d_p.is_file() and d_p.stat().st_size > 256,
            "returncode": int(rc),
            "elapsed_sec": round(time.monotonic() - t0, 2),
            "path": str(d_p),
            "stderr_tail": err_b.decode("utf-8", "ignore")[-800:],
            "info": self.probe_media(d_p) if rc == 0 and d_p.is_file() else {},
        }

    def build_beat_edit(
        self,
        scenes: list[dict[str, Any]],
        audio_path: Any,
        dst: Any,
        width: int = 720,
        height: int = 1280,
        fps: int = 30,
        audio_start: float = 0.0,
        voiceover_path: Any = "",
        voiceover_start: float = 0.0,
        music_vol: float = 0.95,
        voice_vol: float = 1.35,
        fade_out: float = 0.6,
    ) -> dict[str, Any]:
        """One-call Epic Beat-Synced Edit Assembler.
        Each item in `scenes` is a dict: {src, duration, motion='zoom_punch'|'shake_hit'|'whip_pan_left'|
        'whip_pan_right'|'dramatic_push'|'slow_zoom_out'|'pulse_beat', color_grade='none'|'yandere_crimson'|
        'bw_crimson'|'dark_anime'|'cyber_neon'|'warm_vintage', flash_in=True, flash_color='white'|'crimson'|'black',
        rgb_split=True, vignette=True, letterbox=False, start_sec=0.0, text='', text_pos='center', text_color='white'}.
        Renders every scene smoothly at 30fps, concatenates losslessly (-c:v copy), overlays the music track
        from `audio_start` (with optional auto-ducked voiceover/quote at `voiceover_start`), adds smooth fade-out,
        and runs preflight_verify_media()."""
        if not scenes:
            return {"ok": False, "error": "Пустой список сцен для build_beat_edit."}
        aud_p = self._ws_resolve(audio_path)
        if not aud_p.is_file():
            return {"ok": False, "error": f"Музыкальный трек не найден: {aud_p}"}
        d_p = self._ws_resolve(dst)
        vo_p = self._ws_resolve(voiceover_path) if str(voiceover_path or "").strip() else None
        if vo_p is not None and not vo_p.is_file():
            vo_p = None

        w = max(128, int(width or 720) // 2 * 2)
        h = max(128, int(height or 1280) // 2 * 2)
        f = max(15, min(60, int(fps or 30)))

        t0 = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="beat_edit_") as td:
            td_p = Path(td)
            seg_paths: list[Path] = []
            for idx, sc in enumerate(scenes[:24]):
                if not isinstance(sc, dict) or not sc.get("src"):
                    return {"ok": False, "error": f"Сцена #{idx + 1} без поля 'src'."}
                seg_p = td_p / f"seg_{idx:02d}.mkv"
                rr = self.make_edit_clip(
                    src=sc["src"],
                    dst=seg_p,
                    duration=float(sc.get("duration") or 1.6),
                    width=w,
                    height=h,
                    fps=f,
                    motion=str(sc.get("motion") or "zoom_punch"),
                    color_grade=str(sc.get("color_grade") or "none"),
                    flash_in=bool(sc.get("flash_in", True)),
                    flash_color=str(sc.get("flash_color") or "white"),
                    rgb_split=bool(sc.get("rgb_split", True)),
                    vignette=bool(sc.get("vignette", True)),
                    letterbox=bool(sc.get("letterbox", False)),
                    start_sec=float(sc.get("start_sec") or 0.0),
                    text=str(sc.get("text") or ""),
                    text_pos=str(sc.get("text_pos") or "center"),
                    text_color=str(sc.get("text_color") or "white"),
                    font_size=int(sc.get("font_size") or 0),
                )
                if not rr.get("ok"):
                    return {"ok": False, "error": f"Сбой рендера сцены #{idx + 1}: {rr.get('error') or rr.get('stderr_tail', '')[:200]}"}
                seg_paths.append(seg_p)

            list_p = td_p / "concat.txt"
            list_p.write_text("\n".join(f"file '{sp}'" for sp in seg_paths), encoding="utf-8")
            vid_only = td_p / "video_all.mkv"
            rc_cat = self.ffmpeg_run(["-f", "concat", "-safe", "0", "-i", str(list_p), "-c:v", "copy", str(vid_only)], timeout=90)
            if not rc_cat["ok"]:
                return {**rc_cat, "error": f"Ошибка склейки сцен: {rc_cat.get('stderr_tail', '')[:200]}"}

            v_info = self.probe_media(vid_only)
            total_dur = max(0.5, float(v_info.get("duration") or sum(float(sc.get("duration") or 1.6) for sc in scenes)))
            fo = max(0.0, min(total_dur * 0.3, float(fade_out or 0.0)))
            fo_start = max(0.0, total_dur - fo)
            afade_s = f",afade=t=out:st={fo_start:.3f}:d={fo:.3f}" if fo >= 0.1 else ""
            a_st = max(0.0, float(audio_start or 0.0))

            args: list[str] = ["-i", str(vid_only)]
            if a_st > 0.02:
                args += ["-ss", f"{a_st:.3f}"]
            args += ["-stream_loop", "-1", "-i", str(aud_p)]
            if vo_p is not None:
                args += ["-i", str(vo_p)]
                delay_ms = max(0, int(round(max(0.0, float(voiceover_start or 0.0)) * 1000)))
                fc = (
                    f"[1:a]atrim=0:{total_dur:.3f},asetpts=PTS-STARTPTS,aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo,volume={float(music_vol):.2f}[bg];"
                    f"[2:a]asetpts=PTS-STARTPTS,aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo,volume={float(voice_vol):.2f},adelay={delay_ms}:all=1,asetpts=PTS-STARTPTS,apad=whole_dur={total_dur:.3f},atrim=0:{total_dur:.3f},asplit=2[vo][sc];"
                    f"[bg][sc]sidechaincompress=threshold=0.025:ratio=9:attack=15:release=320[ducked];"
                    f"[ducked][vo]amix=inputs=2:duration=first:dropout_transition=2,alimiter=limit=0.95{afade_s}[aout]"
                )
            else:
                fc = (
                    f"[1:a]atrim=0:{total_dur:.3f},asetpts=PTS-STARTPTS,aresample=44100,"
                    f"aformat=sample_fmts=fltp:channel_layouts=stereo,volume={float(music_vol):.2f},alimiter=limit=0.95{afade_s}[aout]"
                )
            args += [
                "-filter_complex", fc,
                "-map", "0:v:0", "-map", "[aout]",
                "-c:v", "copy", "-c:a", "aac", "-b:a", "160k",
                "-movflags", "+faststart", "-shortest", "-threads", "2", str(d_p),
            ]
            rr_mix = self.ffmpeg_run(args, timeout=180)
            if not rr_mix["ok"]:
                return {**rr_mix, "error": f"Ошибка сведения музыки: {rr_mix.get('stderr_tail', '')[:250]}"}

        qa = self.preflight_verify_media(d_p, expect_audio=True)
        return {
            "ok": True,
            "path": str(d_p),
            "scenes_count": len(scenes),
            "elapsed_sec": round(time.monotonic() - t0, 2),
            "preflight": qa,
            "info": qa.get("info") or self.probe_media(d_p),
        }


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

_FONT_DIRS = ("/usr/share/fonts", "/usr/local/share/fonts")
_FONT_PREF = {
    "serif_italic": ("noto/NotoSerif-Italic.ttf", "liberation/LiberationSerif-Italic.ttf", "DejaVuSerif-Italic.ttf"),
    "serif_bold": ("noto/NotoSerif-Bold.ttf", "dejavu/DejaVuSerif-Bold.ttf", "liberation/LiberationSerif-Bold.ttf"),
    "serif": ("dejavu/DejaVuSerif.ttf", "noto/NotoSerif-Regular.ttf", "liberation/LiberationSerif-Regular.ttf"),
    "mono": ("dejavu/DejaVuSansMono.ttf", "paratype/PTM55F.ttf", "liberation/LiberationMono-Regular.ttf"),
    "bold": ("inter/Inter-Bold.otf", "dejavu/DejaVuSans-Bold.ttf", "noto/NotoSans-Bold.ttf"),
    "italic": ("noto/NotoSans-Italic.ttf", "dejavu/DejaVuSans-Oblique.ttf", "liberation/LiberationSans-Italic.ttf"),
    "sans": ("dejavu/DejaVuSans.ttf", "inter/Inter-Regular.otf", "noto/NotoSans-Regular.ttf"),
}


@functools.lru_cache(maxsize=1)
def _font_files() -> tuple[str, ...]:
    dirs = list(_FONT_DIRS)
    try:
        import matplotlib as _mpl  # type: ignore[import-not-found]
        mpl_fonts = os.path.join(_mpl.get_data_path(), "fonts")
        if os.path.isdir(mpl_fonts):
            dirs.append(mpl_fonts)
    except Exception:
        pass
    out: list[str] = []
    for root in dirs:
        for dp, _dn, fns in os.walk(root):
            out.extend(os.path.join(dp, fn) for fn in fns if fn.lower().endswith((".ttf", ".otf", ".ttc")))
    return tuple(out)


def font_fallback(path: str) -> str:
    """Closest installed font for a missing path: same file name elsewhere, else same family kind and style."""
    files = _font_files()
    base = os.path.basename(str(path)).lower()
    for f in files:
        if os.path.basename(f).lower() == base:
            return f
    n = base.replace("-", "").replace("_", "")
    italic = "italic" in n or "oblique" in n
    bold = "bold" in n or "black" in n or "heavy" in n
    serif = "serif" in n and "sans" not in n or any(k in n for k in ("times", "georgia", "garamond", "playfair", "lora", "merriweather"))
    kind = ("mono" if "mono" in n or "courier" in n else
            "serif_italic" if serif and italic else "serif_bold" if serif and bold else "serif" if serif else
            "bold" if bold else "italic" if italic else "sans")
    for rel in _FONT_PREF[kind] + _FONT_PREF["sans"]:
        for f in files:
            if f.endswith("/" + rel) or os.path.basename(f) == os.path.basename(rel):
                return f
    return files[0] if files else ""


def install_font_fallback() -> None:
    """A render must never die on a font path that is missing in this image (it killed a whole video once)."""
    try:
        from PIL import ImageFont
    except Exception:
        return
    if getattr(ImageFont.truetype, "_slavik_fallback", False):
        return
    orig = ImageFont.truetype

    def truetype(font=None, size=10, *a, **kw):
        try:
            return orig(font, size, *a, **kw)
        except OSError:
            if isinstance(font, (str, os.PathLike)):
                alt = font_fallback(os.fspath(font))
                if alt:
                    return orig(alt, size, *a, **kw)
            raise

    truetype._slavik_fallback = True  # type: ignore[attr-defined]
    ImageFont.truetype = truetype
