"""LLMClient layer: LLMAudioIn (extracted from llm.py in v40.5 W3)."""
from __future__ import annotations

from .llm_base import (
    Any,
    Optional,
    Path,
    asyncio,
    base64,
    httpx,
    is_policy_refusal,
    is_stt_refusal,
    log,
    tempfile,
    time,
)
from .llm_chat import LLMChat


class LLMAudioIn(LLMChat):
    async def _transcribe_gemini_direct(
        self, audio_bytes: bytes, mime_type: str = "audio/ogg", *, timestamps: bool = False, prompt: str = ""
    ) -> str:
        """Native Google GenAI audio transcription fallback over rotating keys (zero 400/422 text-only failures)."""
        keys = list(self.settings.google_genai_api_keys or ())
        if not keys or not audio_bytes:
            return ""
        b64 = base64.b64encode(audio_bytes).decode("ascii")
        m_low = (mime_type or "audio/ogg").split(";")[0].strip().lower()
        if not m_low.startswith("audio/"):
            m_low = "audio/ogg"
        stt_prompt = (
            "Дословно расшифруй всю речь из аудиодорожки на языке оригинала с таймкодами [MM:SS] "
            "и пометкой спикеров (если их несколько). Если звучит музыка/песня — кратко укажи её слова/ритм."
            if timestamps
            else "Дословно расшифруй голосовое сообщение на языке оригинала, без комментариев."
        )
        if prompt:
            stt_prompt = prompt
        payload = {
            "contents": [{
                "parts": [
                    {"text": stt_prompt},
                    {"inlineData": {"mimeType": m_low, "data": b64}},
                ]
            }],
            "generationConfig": {"temperature": 0.1, "maxOutputTokens": 1536 if timestamps else 1024},
        }
        stt_models = ("gemini-3.5-flash-lite", "gemini-2.5-flash-lite")
        dead_km = getattr(self, "_gemini_dead_km", None)
        if dead_km is None:
            dead_km = self._gemini_dead_km = set()
        cd_km = getattr(self, "_gemini_429_until", None)
        if cd_km is None:
            cd_km = self._gemini_429_until = {}
        strikes_km = getattr(self, "_gemini_429_strikes", None)
        if strikes_km is None:
            strikes_km = self._gemini_429_strikes = {}
        stt_sem = getattr(self, "_gemini_stt_sem", None)
        if stt_sem is None:
            stt_sem = self._gemini_stt_sem = asyncio.Semaphore(2)
        # Fast-path exit (<0.01ms) when every (model, key) pair is currently dead or cooling down
        now_pre = time.monotonic()
        if all((gm, ki) in dead_km or now_pre < float(cd_km.get((gm, ki), 0.0)) for gm in stt_models for ki in range(len(keys))):
            return ""
        async with stt_sem:
            for gm in stt_models:
                for _ in range(len(keys)):
                    k_idx = self._stt_key_idx % len(keys)
                    self._stt_key_idx = (self._stt_key_idx + 1) % len(keys)
                    if (gm, k_idx) in dead_km or time.monotonic() < float(cd_km.get((gm, k_idx), 0.0)):
                        continue
                    key = keys[k_idx]
                    url = f"https://generativelanguage.googleapis.com/v1beta/models/{gm}:generateContent"
                    t_req = time.monotonic()
                    try:
                        r = await self._http.post(
                            url,
                            headers={"x-goog-api-key": key, "Content-Type": "application/json"},
                            json=payload,
                            timeout=25.0,
                        )
                        lat_ms = int((time.monotonic() - t_req) * 1000)
                        if r.status_code == 200:
                            strikes_km.pop((gm, k_idx), None)
                            data = r.json()
                            parts = (((data.get("candidates") or [{}])[0]).get("content") or {}).get("parts") or []
                            txt = "".join(str(p.get("text") or "") for p in parts if isinstance(p, dict)).strip()
                            if txt and not is_stt_refusal(txt):
                                um = data.get("usageMetadata") or {}
                                self._dispatch_usage(
                                    subsystem="audio",
                                    model=gm,
                                    input_tokens=int(um.get("promptTokenCount") or 0),
                                    output_tokens=int(um.get("candidatesTokenCount") or 0),
                                    latency_ms=lat_ms,
                                    ok=True,
                                )
                                log.info("Gemini direct STT OK via %s (key#%d, %d chars)", gm, k_idx + 1, len(txt))
                                return txt
                            if txt and is_stt_refusal(txt):
                                log.warning("Gemini STT %s returned refusal boilerplate, skipping: %s", gm, txt[:100])
                                continue
                        elif r.status_code == 404 and "new users" in r.text.lower():
                            dead_km.add((gm, k_idx))
                            log.debug("Gemini STT %s key#%d unavailable for new users (cached skip)", gm, k_idx + 1)
                            continue
                        elif r.status_code in (401, 403, 429, 503) or (
                            r.status_code == 400 and ("api key not valid" in r.text.lower() or "api_key_invalid" in r.text.lower())
                        ):
                            if r.status_code == 429:
                                st = int(strikes_km.get((gm, k_idx), 0)) + 1
                                strikes_km[(gm, k_idx)] = st
                                cd_km[(gm, k_idx)] = time.monotonic() + min(1800.0, 120.0 * (3 ** (st - 1)))
                            elif r.status_code in (400, 401, 403):
                                dead_km.add((gm, k_idx))
                            log.warning("Gemini STT %s key#%d HTTP %s, rotating...", gm, k_idx + 1, r.status_code)
                            continue
                        else:
                            log.warning("Gemini STT %s HTTP %s: %s", gm, r.status_code, r.text[:160])
                            break
                    except Exception as e:
                        if isinstance(e, httpx.TimeoutException):
                            # 12.12: flash/flash-lite hung 25 s on every clip of a mashup until the 420 s cap;
                            # a model that just timed out sits out a while so the next clip goes to one that answers.
                            st = int(strikes_km.get((gm, k_idx), 0)) + 1
                            strikes_km[(gm, k_idx)] = st
                            cd_km[(gm, k_idx)] = time.monotonic() + min(900.0, 90.0 * (2 ** (st - 1)))
                        log.warning("Gemini STT %s key#%d error: %s", gm, k_idx + 1, type(e).__name__)
                        continue
        return ""

    WORD_TIME_MODELS = ("fish-audio/transcribe-2-pro:free", "elevenlabs/scribe-v2")

    async def word_times(
        self,
        wav_bytes: bytes,
        language: str = "ru",
        model: str = "",
        *,
        mime_type: str = "audio/wav",
    ) -> list[dict[str, Any]]:
        """Word-level timestamps of a short clip from OpenRouter speech-to-text: [{"word", "start", "end"}].
        Exact word boundaries for archive mashups without any local model (07.12: the laptop is not always on,
        and Kubik must not run models). Free Fish model first, ElevenLabs Scribe as the fallback."""
        if not (wav_bytes and self.settings.openrouter_api_key):
            return []
        m_low = (mime_type or "audio/wav").split(";")[0].strip().lower()
        ext = "ogg" if ("ogg" in m_low or "opus" in m_low) else ("mp3" if "mpeg" in m_low or "mp3" in m_low else ("m4a" if "mp4" in m_low or "m4a" in m_low else "wav"))
        url = f"{self.settings.openrouter_base_url}/audio/transcriptions"
        for mdl_i in ((model,) if model else self.WORD_TIME_MODELS):
            t_req = time.monotonic()
            try:
                r = await self._http.post(
                    url, headers={"Authorization": f"Bearer {self.settings.openrouter_api_key}"},
                    files={"file": (f"w.{ext}", wav_bytes, m_low)},
                    data={"model": mdl_i, "language": language, "response_format": "verbose_json",
                          "timestamp_granularities[]": "word"},
                    timeout=25.0,
                )
                lat_ms = int((time.monotonic() - t_req) * 1000)
                body = r.json() if r.status_code == 200 else None
                words = (body or {}).get("words") if isinstance(body, dict) else None
            except Exception as e:  # noqa: BLE001 - next model
                log.info("word_times %s: %s", mdl_i, type(e).__name__)
                continue
            if words:
                out_w = [{"word": str(w.get("word") or ""), "start": float(w.get("start") or 0.0),
                          "end": float(w.get("end") or 0.0)} for w in words if isinstance(w, dict)]
                if out_w:
                    self._dispatch_usage(
                        subsystem="audio",
                        model=f"openrouter/{mdl_i}",
                        input_tokens=max(1, len(wav_bytes) // 1600),
                        output_tokens=len(out_w),
                        latency_ms=lat_ms,
                        ok=True,
                    )
                    return out_w
        return []

    async def _transcribe_muse_ember_audio(
        self,
        audio_bytes: bytes,
        mime_type: str = "audio/ogg",
        *,
        timestamps: bool = False,
        prompt: str = "",
    ) -> str:
        """Fast OpenRouter multimodal audio STT fallback via Meta Muse Ember (`:free` -> paid `meta/muse-ember`).
        Converts OGG/OPUS/MP3/M4A to compact 16kHz mono WAV (<=90s) when needed, and runs with minimal reasoning."""
        if not (audio_bytes and self.settings.openrouter_api_key):
            return ""
        m_low = (mime_type or "audio/ogg").split(";")[0].strip().lower()
        wav_bytes = b""
        audio_fmt = "wav"
        if audio_bytes[:4] == b"RIFF" and len(audio_bytes) <= 2_600_000:
            wav_bytes = audio_bytes
        else:
            try:
                with tempfile.TemporaryDirectory(prefix="slavik_mstt_") as td:
                    inp = Path(td) / "in.bin"
                    out_wav = Path(td) / "out.wav"
                    inp.write_bytes(audio_bytes)
                    p = await asyncio.create_subprocess_exec(
                        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                        "-i", str(inp), "-t", "90", "-vn", "-ac", "1", "-ar", "16000", str(out_wav),
                        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                    )
                    try:
                        await asyncio.wait_for(p.wait(), timeout=15.0)
                    except asyncio.TimeoutError:
                        try:
                            p.kill()
                        except Exception:
                            pass
                    if out_wav.is_file() and 400 <= out_wav.stat().st_size <= 2_950_000:
                        wav_bytes = out_wav.read_bytes()
            except Exception:
                wav_bytes = b""
        if not wav_bytes:
            if len(audio_bytes) > 2_950_000:
                return ""
            wav_bytes = audio_bytes
            if "mp3" in m_low or "mpeg" in m_low:
                audio_fmt = "mp3"
            elif "wav" in m_low:
                audio_fmt = "wav"
            else:
                return ""

        stt_prompt = (prompt or "").strip() or (
            "Дословно расшифруй всю речь из аудиодорожки на языке оригинала с таймкодами [MM:SS]. "
            "Без лишних комментариев."
            if timestamps
            else "Дословно расшифруй голосовое сообщение на языке оригинала, без комментариев."
        )
        b64 = base64.b64encode(wav_bytes).decode("ascii")
        was_truncated_90s = bool(audio_fmt == "wav" and len(wav_bytes) >= 2_876_000)
        url = f"{self.settings.openrouter_base_url}/chat/completions"
        headers = self._openrouter_headers()
        for mdl_id in self._order_candidates_by_cooldown(["meta/muse-ember-1.1", "meta/muse-ember"]):
            payload = {
                "model": mdl_id,
                "max_tokens": (2048 if timestamps else 1024),
                "reasoning": {"effort": "minimal"},
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": stt_prompt},
                            {"type": "input_audio", "input_audio": {"data": b64, "format": audio_fmt}},
                        ],
                    }
                ],
            }
            t_req = time.monotonic()
            try:
                resp = await self._http.post(url, headers=headers, json=payload, timeout=28.0)
            except Exception as e:
                log.debug("Muse Ember STT %s error: %s", mdl_id, type(e).__name__)
                continue
            lat_ms = int((time.monotonic() - t_req) * 1000)
            if resp.status_code != 200:
                self._mark_model_cooldown(mdl_id, resp.status_code, resp.text[:400])
                self._dispatch_usage(
                    subsystem="audio", model=f"openrouter/{mdl_id}",
                    latency_ms=lat_ms, ok=False, error=f"HTTP {resp.status_code}",
                )
                if resp.status_code in (404, 429):
                    continue
                break
            try:
                data = resp.json()
            except Exception:
                continue
            top_err = data.get("error")
            if isinstance(top_err, dict) and top_err:
                if str(top_err.get("code")) in ("404", "429"):
                    self._mark_model_cooldown(mdl_id, 429, str(top_err))
                    continue
                break
            usage = data.get("usage") or {}
            ch = (data.get("choices") or [{}])[0]
            txt = ((ch.get("message") or {}).get("content") or "").strip()
            if txt and not is_stt_refusal(txt) and not is_policy_refusal(txt, is_error=False):
                self._dispatch_usage(
                    subsystem="audio",
                    model=f"openrouter/{mdl_id}",
                    input_tokens=int(usage.get("prompt_tokens") or 0),
                    output_tokens=int(usage.get("completion_tokens") or 0),
                    latency_ms=lat_ms,
                    ok=True,
                )
                log.info("Muse Ember STT OK via %s (%d chars, %dms)", mdl_id, len(txt), lat_ms)
                return (f"{txt}\n[обрезано на 90с]" if was_truncated_90s else txt)
        return ""

    async def hear_clip(self, wav_bytes: bytes, prompt: str) -> str:
        """Short-clip transcription with a caller's prompt (word mashup ear check); '' when STT is unavailable."""
        txt = await self._transcribe_gemini_direct(wav_bytes, mime_type="audio/wav", prompt=prompt)
        if txt:
            return txt
        if wav_bytes and self.settings.openrouter_api_key:
            try:
                # Independent OpenRouter STT fallback when all direct Gemini keys hit 429 (prefer Scribe as 2nd ear)
                wt = await self.word_times(wav_bytes, language="ru", model="elevenlabs/scribe-v2")
                if not wt:
                    wt = await self.word_times(wav_bytes, language="ru")
                if wt:
                    return " ".join(str(w.get("word") or "").strip() for w in wt if str(w.get("word") or "").strip())
            except Exception as e:  # noqa: BLE001
                log.debug("hear_clip OpenRouter fallback failed: %s", type(e).__name__)
            try:
                muse_txt = await self._transcribe_muse_ember_audio(wav_bytes, mime_type="audio/wav", prompt=prompt)
                if muse_txt:
                    return muse_txt
            except Exception as e:  # noqa: BLE001
                log.debug("hear_clip Muse Ember fallback failed: %s", type(e).__name__)
        return ""

    async def transcribe_audio(
        self, audio_bytes: bytes, mime_type: str = "audio/ogg", model: Optional[str] = None, *, timestamps: bool = False
    ) -> str:
        if not audio_bytes:
            return ""
        mdl = model or self.settings.default_audio_model
        has_direct_keys = bool(self.settings.google_genai_api_keys)
        now = time.monotonic()
        # Prefer direct Google GenAI STT when keys are present and model is default Gemini STT (or proxy is cooling down after 403/503)
        prefer_direct = has_direct_keys and (
            mdl == self.settings.default_audio_model
            or mdl.startswith("gemini-")
            or now < float(getattr(self, "_audio_proxy_cooldown_until", 0.0) or 0.0)
        )
        if prefer_direct:
            direct_txt = (
                await self._transcribe_gemini_direct(audio_bytes, mime_type=mime_type, timestamps=True)
                if timestamps
                else await self._transcribe_gemini_direct(audio_bytes, mime_type=mime_type)
            )
            if direct_txt and not is_stt_refusal(direct_txt):
                return direct_txt
        bad_audio_models = getattr(self, "_audio_proxy_bad_models", None)
        if bad_audio_models is None:
            bad_audio_models = self._audio_proxy_bad_models = set()
        # Gemini listens only on the official keys, already tried above
        if not mdl.startswith("gemini-") and mdl not in bad_audio_models and now >= float(getattr(self, "_audio_proxy_cooldown_until", 0.0) or 0.0):
            b64 = base64.b64encode(audio_bytes).decode("ascii")
            m_low = (mime_type or "audio/ogg").lower()
            if "ogg" in m_low or "opus" in m_low:
                fmt = "ogg"
            elif "mpeg" in m_low or "mp3" in m_low:
                fmt = "mp3"
            elif "mp4" in m_low or "m4a" in m_low:
                fmt = "mp4"
            else:
                fmt = "wav"
            messages = [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "Дословно расшифруй голосовое сообщение на языке оригинала, без комментариев."},
                        {"type": "input_audio", "input_audio": {"data": b64, "format": fmt}},
                    ],
                }
            ]
            try:
                # Never fall back to text-only chat models (grok-4.6 / gpt-6-luna reject input_audio with 400/422)
                res = await self.chat_complete(
                    messages,
                    model=mdl,
                    temperature=0.1,
                    reasoning_effort="none",
                    max_tokens=1024,
                    session_key="audio",
                    allow_fallback=False,
                )
                txt = (res.get("content") or "").strip()
                if txt and not is_stt_refusal(txt):
                    return txt
                if txt and is_stt_refusal(txt):
                    log.warning("Proxy STT %s returned refusal boilerplate, rejecting: %s", mdl, txt[:100])
            except Exception as e:
                err_s = str(e)
                if any(code in err_s for code in ("403", "503", "auth_unavailable", "disabled")):
                    self._audio_proxy_cooldown_until = time.monotonic() + 1800.0
                    log.warning("Audio proxy %s failed (%s) — cooling down 30m", mdl, err_s[:120])
                elif "audio_input_unavailable" in err_s.lower() or ("400" in err_s and "audio" in err_s.lower()):
                    bad_audio_models.add(mdl)
                    log.warning("Audio proxy model %s does not accept audio input (cached skip)", mdl)
                else:
                    log.warning("Audio transcription via %s failed: %s — trying Gemini direct STT fallback", mdl, e)
        if not prefer_direct and has_direct_keys:
            direct_txt = (
                await self._transcribe_gemini_direct(audio_bytes, mime_type=mime_type, timestamps=True)
                if timestamps
                else await self._transcribe_gemini_direct(audio_bytes, mime_type=mime_type)
            )
            if direct_txt and not is_stt_refusal(direct_txt):
                return direct_txt
        # OpenRouter STT fallback when direct Gemini keys hit 429 and proxy audio is unavailable/cooling down
        if self.settings.openrouter_api_key:
            try:
                wt = await self.word_times(audio_bytes, mime_type=mime_type)
                if wt:
                    if timestamps:
                        # Group words into ~3 s timestamped chunks so inspect_video keeps [MM:SS] markers
                        parts_t: list[str] = []
                        cur_t = -10.0
                        buf_w: list[str] = []
                        for w in wt:
                            st_w = float(w.get("start") or 0.0)
                            wd = str(w.get("word") or "").strip()
                            if not wd:
                                continue
                            if st_w - cur_t >= 3.0:
                                if buf_w:
                                    parts_t.append(" ".join(buf_w))
                                cur_t = st_w
                                m_i, s_i = divmod(int(max(0.0, st_w)), 60)
                                buf_w = [f"[{m_i:02d}:{s_i:02d}]", wd]
                            else:
                                buf_w.append(wd)
                        if buf_w:
                            parts_t.append(" ".join(buf_w))
                        txt_or = "\n".join(parts_t).strip()
                    else:
                        txt_or = " ".join(str(w.get("word") or "").strip() for w in wt if str(w.get("word") or "").strip())
                    if txt_or and not is_stt_refusal(txt_or):
                        return txt_or
            except Exception as e:
                log.debug("OpenRouter STT fallback skipped: %s", type(e).__name__)
            try:
                muse_txt = await self._transcribe_muse_ember_audio(
                    audio_bytes, mime_type=mime_type, timestamps=timestamps
                )
                if muse_txt and not is_stt_refusal(muse_txt):
                    return muse_txt
            except Exception as e:
                log.debug("OpenRouter Muse Ember STT fallback skipped: %s", type(e).__name__)
        return ""
