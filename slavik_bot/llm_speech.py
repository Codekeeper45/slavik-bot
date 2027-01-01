"""LLMClient layer: LLMSpeech (extracted from llm.py in v40.5 W3)."""
from __future__ import annotations

from .llm_base import (
    Any,
    Optional,
    Path,
    asyncio,
    httpx,
    is_gemini_voice,
    log,
    re,
    resolve_gemini_voice,
    tempfile,
    time,
)
from .llm_core import LLMCore


class LLMSpeech(LLMCore):
    @staticmethod
    def _prepare_fish_s21_text(raw_txt: str, *, style: str = "", pace: str = "") -> tuple[str, float]:
        """Prepare text & prosody speed for Fish Audio S2.1 Pro while preserving bracket emotion tags."""
        _ru_tag_map = {
            "смеётся": "laugh", "смеется": "laugh", "смех": "laugh",
            "усмехается": "chuckle", "хихикает": "chuckle",
            "вздыхает": "sigh", "вздох": "sigh",
            "шёпотом": "whisper", "шепотом": "whisper", "шёпот": "whisper",
            "напевает": "singing", "поёт": "singing", "поет": "singing",
            "радостно": "excited", "восторженно": "excited",
            "грустно": "sad", "печально": "sad",
            "злобно": "angry", "яростно": "angry",
            "саркастично": "sarcastically", "иронично": "sarcastically",
            "пауза": "pause", "кричит": "shouting",
        }
        def _norm_tag(m: re.Match[str]) -> str:
            inner = m.group(1).strip()
            low = inner.lower()
            mapped = _ru_tag_map.get(low)
            return f"[{mapped}]" if mapped else f"[{inner}]"

        txt = re.sub(r"\s*\|\|\s*", "\n", raw_txt)
        txt = re.sub(r"[*_`~]+", "", txt)
        txt = re.sub(r"\[([^\]]{1,48})\]", _norm_tag, txt).strip()
        st = (style or "").strip()
        _has_emotion_tag = bool(
            re.search(
                r"\[(?:laugh|chuckle|sigh|whisper|singing|excited|sad|angry|sarcastically|shouting)\]",
                txt,
                re.I,
            )
        )
        if st and not _has_emotion_tag:
            st_low = st.lower()
            # Strictly word-bounded patterns so "урок"/"широкий"/"teasing"/"breakfast" NEVER false-trigger tags!
            if re.search(r"(?<![а-яёa-z])(?:напев\w*|по[ёе]т|песн\w*|рок|sing(?:ing)?)(?![а-яёa-z])", st_low):
                txt = f"[singing] {txt}"
            elif re.search(r"(?<![а-яёa-z])(?:ш[ёе]пот\w*|тихо|whisper\w*|асмр|asmr)(?![а-яёa-z])", st_low):
                txt = f"[whisper] {txt}"
            elif re.search(r"(?<![а-яёa-z])(?:ирони\w*|сарка\w*|едк\w*|sarcast\w*)(?![а-яёa-z])", st_low):
                txt = f"[sarcastically] {txt}"
            elif re.search(r"(?<![а-яёa-z])(?:груст\w*|печал\w*|драм\w*|sad)(?![а-яёa-z])", st_low):
                txt = f"[sad] {txt}"
            elif re.search(r"(?<![а-яёa-z])(?:бодр\w*|энерг\w*|весел\w*|радост\w*|excited)(?![а-яёa-z])", st_low):
                txt = f"[excited] {txt}"
        speed = 1.0
        p_low = (pace or "").lower()
        if re.search(r"(?<![а-яёa-z])(?:медлен\w*|спокой\w*|тягуч\w*|slow)(?![а-яёa-z])", p_low):
            speed = 0.90
        elif re.search(r"(?<![а-яёa-z])(?:быстр\w*|бодр\w*|динамич\w*|fast)(?![а-яёa-z])", p_low):
            speed = 1.10
        out_txt = (txt[:1400] or raw_txt[:1400])
        # Strip any unclosed trailing "[tag" caused by 1400-char slicing so Fish Audio never reads broken brackets aloud!
        if "[" in out_txt and out_txt.rfind("[") > out_txt.rfind("]"):
            out_txt = out_txt[: out_txt.rfind("[")].rstrip()
        return (out_txt or raw_txt[:1400]), speed

    async def synthesize_voice_ogg(
        self,
        text: str,
        provider: Optional[str] = None,
        voice: Optional[str] = None,
        *,
        style: str = "",
        scene: str = "",
        pace: str = "",
        accent: str = "",
        speakers: Optional[list[dict[str, str]]] = None,
        meta_out: Optional[dict[str, Any]] = None,
        exact_voice: bool = False,
    ) -> bytes:
        """`exact_voice`: this voice or the provider's own error. Another voice would be thrown away after 5-6 s anyway."""
        from .fish_voice import is_fish_voice_id

        raw_txt = (text or "").strip()
        if not raw_txt:
            raise ValueError("Пустой текст для озвучки")
        explicit_prov = (provider or "").strip().lower()
        explicit_voice = (voice or "").strip()
        prov = explicit_prov or (self.settings.default_tts_provider or "fish").lower()
        # Only inherit default_tts_voice (a Fish hex ID) when using Fish or default provider — never hijack explicit provider="gemini"|"grok"|"edge"!
        vc_raw = explicit_voice or (self.settings.default_tts_voice if prov == "fish" else "") or ""
        vc_raw = vc_raw.strip()
        # Allow stored "VoiceName | default style" syntax in voice_override
        eff_style = (style or "").strip()
        if "|" in vc_raw:
            vc_part, st_part = vc_raw.split("|", 1)
            vc = vc_part.strip()
            if not eff_style and st_part.strip():
                eff_style = st_part.strip()
        else:
            vc = vc_raw

        # Resolve verified Fish character names (e.g. 'Гемини', 'Гемма', 'Клод', 'Тостер') directly to hex voice_id
        from .fish_voice import local_fish_voice
        if vc and not is_fish_voice_id(vc) and not is_gemini_voice(vc) and not vc.startswith(("ru-", "kk-", "uk-", "en-")):
            resolved_vc = local_fish_voice(vc)
            if resolved_vc:
                vc = resolved_vc

        from .fish_voice import FISH_DIALOGUE_LIMIT, fish_segments, resolve_dialogue
        fish_speakers_map: dict[str, str] = {}
        if speakers:
            result = await resolve_dialogue(
                speakers, fish=getattr(self, "fish", None), fish_available=bool(self.settings.fish_audio_api_key),
                gemini_available=self.gemini_tts.available)
            if not result["ok"]:
                if meta_out is not None:
                    meta_out.update(result)
                raise ValueError(result)
            speakers = result["speakers"]
            prov = result["provider"]
            if prov == "fish":
                fish_speakers_map = {sp["name"].lower(): sp["voice"] for sp in speakers}
        if len(fish_speakers_map) == 1:
            _only_sp_name, _only_sp_vid = next(iter(fish_speakers_map.items()))
            vc = _only_sp_vid
            speakers = None
            if _only_sp_name:
                raw_txt = re.sub(rf"^(?:{re.escape(_only_sp_name)})\s*:\s*", "", raw_txt, flags=re.I | re.M).strip() or raw_txt
            fish_speakers_map.clear()
            prov = "fish"
            explicit_voice = True

        # Smart provider routing: Fish multi-speaker OR explicit Fish hex ID -> fish;
        # Edge neural ID -> edge; Gemini 2-speaker or explicit Gemini name -> gemini; otherwise honor prov!
        if fish_speakers_map:
            prov = "fish"
        elif speakers and self.gemini_tts.available:
            prov = "gemini"
        elif explicit_voice and is_fish_voice_id(vc) and self.settings.fish_audio_api_key:
            prov = "fish"
        elif vc.startswith(("ru-", "kk-", "uk-", "en-")):
            prov = "edge"
        elif is_gemini_voice(vc) and self.gemini_tts.available and prov not in ("edge", "grok"):
            prov = "gemini"

        raw_audio: Optional[bytes] = None
        ext = "mp3"
        tried_gemini = False

        # 1. Primary: Fish Audio S3 Pro Free (native 48kHz OGG Opus + emotion tags + multi-voice + community voices!)
        if prov == "fish" and self.settings.fish_audio_api_key:
            fish_model = (getattr(self.settings, "fish_audio_model", "") or "s3-pro-free").strip()

            async def _call_fish_once(text_seg: str, ref_vid: str, seg_style: str = "") -> tuple[bytes, str]:
                f_txt, f_spd = self._prepare_fish_s21_text(text_seg, style=seg_style or eff_style, pace=pace)
                body_f: dict[str, Any] = {
                    "text": f_txt,
                    "format": "opus",
                    "opus_bitrate": 48000,
                    "latency": "balanced",
                    "normalize": True,
                }
                if f_spd != 1.0:
                    body_f["prosody"] = {"speed": f_spd, "volume": 0}
                if is_fish_voice_id(ref_vid):
                    body_f["reference_id"] = ref_vid
                models_try = [fish_model]
                if fish_model != "s2.1-pro-free":
                    models_try.append("s2.1-pro-free")
                # v38.5 (P1.4): Put healthy (non-cooled) Fish models first so a hanging s3-pro-free never burns 45s every turn!
                models_ordered = sorted(models_try, key=lambda m: (1 if self.health.remaining(f"fish:{m}") > 0 else 0, models_try.index(m)))
                fish_timeout = 12.0 if len(text_seg) <= 450 else 24.0
                last_exc: Optional[Exception] = None
                for fm in models_ordered:
                    route_k = f"fish:{fm}"
                    if len(models_ordered) > 1 and not self.health.acquire(route_k):
                        continue
                    req_started = time.monotonic()
                    status_code = 0
                    try:
                        rf = await self._http.post(
                            "https://api.fish.audio/v1/tts",
                            headers={
                                "Authorization": f"Bearer {self.settings.fish_audio_api_key}",
                                "Content-Type": "application/json",
                                "model": fm,
                            },
                            json=body_f,
                            timeout=fish_timeout,
                        )
                        status_code = int(rf.status_code)
                        rf.raise_for_status()
                        if not rf.content or len(rf.content) < 64:
                            raise RuntimeError(f"Fish Audio returned empty body ({len(rf.content or b'')} bytes)")
                        self.health.finish(route_k, status_code, started_at=req_started)
                        return rf.content, fm
                    except Exception as ex_f:
                        if isinstance(ex_f, httpx.TimeoutException):
                            status_code = 504
                        self.health.finish(route_k, status_code, str(ex_f)[:200], started_at=req_started)
                        last_exc = ex_f
                if last_exc is None:
                    # All routes cooled: force one direct probe on s2.1-pro-free fallback
                    fb_m = "s2.1-pro-free" if "s2.1-pro-free" in models_try else fish_model
                    rf = await self._http.post(
                        "https://api.fish.audio/v1/tts",
                        headers={
                            "Authorization": f"Bearer {self.settings.fish_audio_api_key}",
                            "Content-Type": "application/json",
                            "model": fb_m,
                        },
                        json=body_f,
                        timeout=fish_timeout,
                    )
                    rf.raise_for_status()
                    return rf.content, fb_m
                raise last_exc

            # 1a. Multi-speaker Fish S3 Pro Free dialogue synthesis (splits "Speaker: text" lines & joins smoothly!)
            if fish_speakers_map:
                segs = fish_segments(raw_txt, fish_speakers_map)
                sem = asyncio.Semaphore(4)

                async def render_segment(vid, speech):
                    async with sem:
                        return await _call_fish_once(speech, vid)

                parts = await asyncio.gather(*(render_segment(v, t) for v, t in segs[:FISH_DIALOGUE_LIMIT]),
                                             return_exceptions=True)
                if meta_out is not None:
                    meta_out.update(total_lines=len(segs), synthesized_lines=sum(isinstance(p, tuple) for p in parts),
                                    truncated_lines=len(segs) - len(parts))
                for part in parts:
                    if isinstance(part, BaseException):
                        raise part
                models = [model for _, model in parts]
                with tempfile.TemporaryDirectory(prefix="fish_multi_") as td_m:
                    td_mp = Path(td_m)
                    part_files = []
                    for si, (audio_b, _) in enumerate(parts):
                        pp = td_mp / f"p{si:02d}.ogg"
                        pp.write_bytes(audio_b)
                        part_files.append(pp)
                    out_m = td_mp / "multi.ogg"
                    if len(part_files) == 1 and part_files[0].read_bytes()[:4] == b"OggS":
                        ogg_all = part_files[0].read_bytes()
                    else:
                        inp_args: list[str] = []
                        f_parts: list[str] = []
                        for pi, pf in enumerate(part_files):
                            inp_args += ["-i", str(pf)]
                            f_parts.append(f"[{pi}:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=mono,apad=pad_dur=0.20[a{pi}]")
                        cat_in = "".join(f"[a{pi}]" for pi in range(len(part_files)))
                        fc_m = ";".join(f_parts) + f";{cat_in}concat=n={len(part_files)}:v=0:a=1,dynaudnorm=f=100:g=5:p=0.90[out]"
                        cmd_m = [
                            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                            *inp_args, "-filter_complex", fc_m, "-map", "[out]",
                            "-c:a", "libopus", "-b:a", "48k", "-ar", "48000", "-ac", "1", str(out_m),
                        ]
                        pm = await asyncio.create_subprocess_exec(*cmd_m, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
                        try:
                            if await asyncio.wait_for(pm.wait(), timeout=60.0):
                                raise ValueError("multivoice_encoding_failed")
                        finally:
                            if pm.returncode is None:
                                pm.kill()
                                await pm.wait()
                        ogg_all = out_m.read_bytes() if out_m.is_file() and out_m.stat().st_size > 256 else b""
                if not ogg_all:
                    raise ValueError("empty_multivoice_audio")
                if meta_out is not None:
                    meta_out.update(provider="fish", model=",".join(dict.fromkeys(models)), models=models,
                                    voice=f"multi({len(fish_speakers_map)})")
                return ogg_all

            # 1b. Single-voice Fish S3 Pro Free
            try:
                content_f, used_fm = await _call_fish_once(raw_txt, vc)
                if content_f[:4] == b"OggS":
                    if isinstance(meta_out, dict):
                        meta_out.update({"provider": "fish", "model": used_fm, "voice": vc or "default"})
                    log.info("Fish Audio TTS OK: model=%s voice=%s bytes=%d (native opus)", used_fm, vc or "default", len(content_f))
                    return content_f
                if isinstance(meta_out, dict):
                    meta_out.update({"provider": "fish", "model": used_fm, "voice": vc or "default"})
                raw_audio = content_f
                ext = "ogg"
            except Exception as e:
                if exact_voice:
                    raise
                log.warning("Fish Audio TTS (%s) failed, falling back to Gemini/Edge: %s", fish_model, e)

        # 2. Gemini 3.8 / 3.1 Flash TTS (multi-key rotation + 30 voices + 2-speaker scripts)
        if raw_audio is None and prov == "gemini" and self.gemini_tts.available:
            tried_gemini = True
            try:
                ogg, v_lbl, mdl = await self.gemini_tts.synthesize_ogg(
                    raw_txt,
                    voice=vc or "Puck",
                    style=eff_style,
                    scene=scene,
                    pace=pace,
                    accent=accent,
                    speakers=speakers,
                )
                if isinstance(meta_out, dict):
                    meta_out.update({"provider": "gemini", "model": str(mdl or "gemini-tts"), "voice": str(v_lbl or vc or "Puck")})
                log.info("Gemini TTS OK: model=%s voice=%s bytes=%d", mdl, v_lbl, len(ogg))
                return ogg
            except Exception as e:
                if speakers or exact_voice:
                    raise
                log.warning("Gemini TTS failed, falling back to backup TTS: %s", e)

        clean = re.sub(r"\[[^\]]{1,40}\]", " ", raw_txt)
        clean = re.sub(r"[*_`~|]+", " ", clean).strip()[:900] or raw_txt[:900]

        if raw_audio is None and prov == "grok":
            try:
                r = await self._http.post(
                    f"{self.settings.cliproxy_base_url}/audio/speech",
                    headers=self._cliproxy_headers(),
                    json={"model": "grok-voice-tts-1.0", "input": clean, "voice": vc or "leo", "response_format": "mp3"},
                    timeout=45.0,
                )
                r.raise_for_status()
                if not r.content or len(r.content) < 64:
                    raise RuntimeError("Grok TTS returned empty audio")
                if isinstance(meta_out, dict):
                    meta_out.update({"provider": "grok", "model": "grok-voice-tts-1.0", "voice": vc or "leo"})
                raw_audio = r.content
                ext = "mp3"
            except Exception as e:
                if exact_voice:
                    raise
                log.warning("Grok TTS failed, falling back: %s", e)

        # Single unified Gemini TTS fallback before unauthenticated edge-tts (NEVER called twice!)
        if raw_audio is None and not tried_gemini and not exact_voice and self.gemini_tts.available:
            tried_gemini = True
            try:
                ogg, v_lbl, mdl = await self.gemini_tts.synthesize_ogg(
                    raw_txt if prov == "fish" else clean,
                    voice=resolve_gemini_voice(vc or "Puck")["name"],
                    style=eff_style, scene=scene, pace=pace, accent=accent, speakers=speakers,
                )
                if isinstance(meta_out, dict):
                    meta_out.update({"provider": "gemini", "model": str(mdl or "gemini-tts"), "voice": str(v_lbl or "Puck"), "fallback": "1"})
                log.info("%s->Gemini TTS fallback OK: model=%s voice=%s", prov, mdl, v_lbl)
                return ogg
            except Exception as ge:
                log.warning("%s->Gemini fallback failed: %s", prov, ge)

        if raw_audio is None:
            import edge_tts
            attempts = []
            if vc and vc.startswith(("ru-", "kk-", "uk-", "en-")):
                attempts.append((vc, {}))
            # Put verified working multilingual/regional voices first so fallback is instant
            if not exact_voice:
                attempts.extend([
                    ("kk-KZ-DauletNeural", {}),
                    ("en-US-AvaMultilingualNeural", {}),
                    ("kk-KZ-AigulNeural", {}),
                    ("ru-RU-DmitryNeural", {}),
                    ("ru-RU-SvetlanaNeural", {}),
                ])
            seen = set()
            last_err: Optional[Exception] = None
            for ev, kw in attempts:
                if ev in seen:
                    continue
                seen.add(ev)
                try:
                    comm = edge_tts.Communicate(clean, voice=ev, **kw)
                    buf = bytearray()
                    async for chunk in comm.stream():
                        if chunk["type"] == "audio":
                            buf.extend(chunk["data"])
                    if len(buf) > 400:
                        raw_audio = bytes(buf)
                        ext = "mp3"
                        if isinstance(meta_out, dict):
                            meta_out.update({"provider": "edge", "model": "edge-tts", "voice": ev, "fallback": "1" if prov != "edge" else "0"})
                        break
                except Exception as ee:
                    last_err = ee
                    log.debug("edge-tts voice %s failed: %s", ev, ee)
            if not raw_audio:
                raise RuntimeError(f"TTS недоступен: {last_err or f'голоса {vc} нет у подключённых провайдеров'}")

        with tempfile.TemporaryDirectory() as td:
            inp = Path(td) / f"in.{ext}"
            out = Path(td) / "out.ogg"
            inp.write_bytes(raw_audio)
            proc = await asyncio.create_subprocess_exec(
                "ffmpeg", "-y", "-i", str(inp), "-c:a", "libopus", "-b:a", "36k", "-vbr", "on", "-ac", "1", str(out),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                rc = await asyncio.wait_for(proc.wait(), timeout=60.0)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
                raise RuntimeError("ffmpeg завис при конвертации голосового")
            if rc != 0 or not out.exists():
                raise RuntimeError("ffmpeg не смог сконвертировать голосовое в ogg/opus")
            return out.read_bytes()
