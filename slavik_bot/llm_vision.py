"""LLMClient layer: LLMVision (extracted from llm.py in v40.5 W3)."""
from __future__ import annotations

from .llm_base import (
    Any,
    CUSTOM_PREFIX,
    DEFAULT_MUSE_OPENCODE_MODEL,
    DecisionProviderCooldownError,
    FALLBACK_VISION_MODELS,
    GOOGLE_OPENAI_URL,
    Optional,
    Path,
    Sequence,
    _has_media_observation,
    _insert_substitutes,
    asyncio,
    base64,
    current_ihkdev_safety_scope,
    httpx,
    ihkdev_safety_scope,
    infer_subsystem_from_session,
    io,
    is_allowed_on_free_google_keys,
    is_ihkdev_strict_model,
    is_policy_refusal,
    is_usable_vision_desc,
    log,
    preferred_muse_vision_fallbacks,
    preferred_muse_vision_model,
    re,
    tempfile,
    time,
)
from .llm_audio_in import LLMAudioIn


class LLMVision(LLMAudioIn):
    async def vision_describe(
        self,
        image_bytes: bytes,
        mime_type: str = "image/jpeg",
        prompt: str = "Кратко и точно опиши на русском, что изображено на картинке (1–2 предложения, только суть).",
        model: Optional[str] = None,
        allow_fallback: bool = True,
        fallback_models: Optional[list[str]] = None,
        allow_nsfw: bool = False,
        reasoning_effort: str = "none",
        session_key: str = "vision",
        observation: Optional[dict[str, Any]] = None,
    ) -> str:
        from . import llm as _facade

        with ihkdev_safety_scope(allow_nsfw=allow_nsfw):
            mdl = model or ("gemini-3.5-flash-lite" if self.settings.google_genai_api_keys else self.settings.default_aux_model)
            b64 = base64.b64encode(image_bytes).decode("ascii")
            eff_prompt = prompt
            if allow_nsfw:
                eff_prompt = (
                    "Контекст: закрытый взрослый чат (18+, NSFW разрешён владельцем). "
                    "Отвечай прямо, точно и объективно на запрос ниже без ханжества и отказов "
                    "(исключение — только нелегальный контент с несовершеннолетними).\n"
                    + prompt
                )
            messages = [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": eff_prompt},
                        {"type": "image_url", "image_url": {"url": f"data:{mime_type};base64,{b64}"}},
                    ],
                }
            ]
            cands: list[str] = [mdl]
            _mdl_low = str(mdl or "").lower()
            if allow_fallback and ("muse-ember" in _mdl_low or "muse-spark" in _mdl_low):
                if str(mdl or "").endswith(":free"):
                    for _fb_m in (
                        (DEFAULT_MUSE_OPENCODE_MODEL if self.settings.opencode_go_api_key else ""),
                        "openrouter/meta/muse-ember-1.1",
                        "openrouter/meta/muse-ember",
                    ):
                        if _fb_m and _fb_m not in cands:
                            cands.append(_fb_m)
                elif str(mdl or "").startswith(CUSTOM_PREFIX):
                    if self.settings.opencode_go_api_key and DEFAULT_MUSE_OPENCODE_MODEL not in cands:
                        cands.append(DEFAULT_MUSE_OPENCODE_MODEL)
                    if self.settings.openrouter_api_key:
                        for _fb_m in ("openrouter/meta/muse-ember-1.1", "openrouter/meta/muse-ember"):
                            if _fb_m not in cands:
                                cands.append(_fb_m)
                elif str(mdl or "").startswith("opencode-go/") and self.settings.openrouter_api_key:
                    for _fb_m in ("openrouter/meta/muse-ember-1.1", "openrouter/meta/muse-ember"):
                        if _fb_m not in cands:
                            cands.append(_fb_m)
            if allow_fallback:
                google_vis_fb = ("gemini-3.5-flash-lite",) if self.settings.google_genai_api_keys else ()
                opencode_vis_fb = (
                    (DEFAULT_MUSE_OPENCODE_MODEL, "opencode-go/qwen3.8-flash")  # 2.6 s against 23-36 s
                    if (self.settings.opencode_go_api_key and not self.is_opencode_go_cooled())
                    else ()
                )
                custom_vis_fb = (
                    ("custom/gpt-6.1-terra",)
                    if (self.custom_base_url and self.custom_api_key and not allow_nsfw)
                    else ()
                )
                for fm in [
                    *(fallback_models or ()),
                    *google_vis_fb,
                    *opencode_vis_fb,
                    self.settings.default_chat_model,
                    *custom_vis_fb,
                    self.settings.default_aux_model,
                    *FALLBACK_VISION_MODELS,
                ]:
                    fms = str(fm or "").strip()
                    if fms and fms not in cands:
                        cands.append(fms)
            cands = list(self._order_candidates_by_cooldown(cands))
            last_err: Optional[Exception] = None
            last_txt = ""
            vis_aup_checked = False
            vis_aup_reason = ""
            vis_aup_logged = False
            idx_c = 0
            while idx_c < len(cands):
                cand = cands[idx_c]
                idx_c += 1
                if self._cooldown_remaining(cand) > 0:
                    continue
                # Lazy per-candidate IHKDEV AUP check: 0ms when primary is direct Google `gemini-3.5-flash-lite` or CLIProxy!
                if is_ihkdev_strict_model(cand):
                    if current_ihkdev_safety_scope()["allow_nsfw"]:
                        vis_aup_reason = "chat_allow_nsfw"
                    elif not vis_aup_checked:
                        vis_aup_reason = await self._ihkdev_aup_risk_reason(
                            messages,
                            allow_nsfw_hint=allow_nsfw,
                            prompt_text=prompt,
                        )
                        vis_aup_checked = True
                    if vis_aup_reason:
                        if not vis_aup_logged:
                            vis_aup_logged = True
                            rem_safe_v = [c for c in cands[idx_c:] if not is_ihkdev_strict_model(c)]
                            if not rem_safe_v or idx_c == 1:
                                sub_vis = self._ihkdev_safe_substitutes(
                                    cand,
                                    allow_nsfw=(allow_nsfw or vis_aup_reason == "chat_allow_nsfw"),
                                    needs_vision=True,
                                )
                                next_v = _insert_substitutes(cands, idx_c, sub_vis)
                            else:
                                next_v = rem_safe_v[0]
                            log.warning("IHKDEV AUP guard (vision) rerouted %s -> %s (%s)", cand, next_v, vis_aup_reason)
                            _facade.emit_event(
                                "ihkdev_aup_reroute",
                                ok=True,
                                echo_info=True,
                                data={
                                    "from_model": cand,
                                    "to_model": next_v,
                                    "reason": vis_aup_reason,
                                    "session_key": session_key or "vision",
                                    "chat_id": current_ihkdev_safety_scope().get("chat_id", 0),
                                },
                            )
                        continue
                try:
                    _eff_c = reasoning_effort or "none"
                    if _eff_c.strip().lower() == "minimal" and "muse-ember" not in cand.lower() and "muse-spark" not in cand.lower():
                        _eff_c = "none"
                    res = await self.chat_complete(
                        messages,
                        model=cand,
                        temperature=0.2,
                        reasoning_effort=_eff_c,
                        max_tokens=2048,
                        session_key=session_key or "vision",
                        allow_fallback=(allow_fallback and idx_c == len(cands)),
                    )
                    if observation is not None:
                        observation["model"] = res.get("model") or cand
                    txt = (res.get("content") or "").strip()
                    if is_usable_vision_desc(txt):
                        return txt
                    last_txt = txt if is_usable_vision_desc(txt) else ""
                    if idx_c < len(cands):
                        log.warning("Vision model %s refused/empty (%r), trying fallback %s", cand, txt[:80], cands[idx_c])
                        continue
                    return txt
                except Exception as e:
                    last_err = e
                    if idx_c < len(cands):
                        log.warning("Vision model %s failed (%s), trying fallback %s", cand, str(e)[:140], cands[idx_c])
                        continue
            if last_txt:
                return last_txt
            raise last_err or DecisionProviderCooldownError("all_providers_cooled")

    async def ocr_image(
        self,
        image_bytes: bytes,
        mime_type: str = "image/jpeg",
        *,
        hint: str = "",
        allow_nsfw: bool = False,
        fallback_model: Optional[str] = None,
    ) -> str:
        """High-accuracy multimodal VLM OCR via Meta Muse Ember (`:free` -> paid `meta/muse-ember` -> aux vision).
        Reads stylized fonts, Russian meme captions, tilted text, tiny nameplates, and screenshots cleanly.
        In `allow_nsfw=True` chats, routes directly to the non-moderated vision model."""
        if not image_bytes or len(image_bytes) < 64:
            return ""
        fb_m = (fallback_model or "").strip() or self.settings.default_aux_model
        oc_ocr_fb = (
            [DEFAULT_MUSE_OPENCODE_MODEL, "opencode-go/qwen3.8-flash"]
            if (self.settings.opencode_go_api_key and not self.is_opencode_go_cooled())
            else []
        )
        if (not allow_nsfw) and self.has_google_keys_for("gemini-3.5-flash-lite"):
            mdl = "gemini-3.5-flash-lite"
            fb_list = [*oc_ocr_fb, *([fb_m] if fb_m and fb_m != mdl and fb_m not in oc_ocr_fb else [])] or None
            ocr_effort = "none"
        elif oc_ocr_fb:
            mdl = oc_ocr_fb[0]
            fb_list = [*oc_ocr_fb[1:], *([fb_m] if fb_m and fb_m not in oc_ocr_fb else [])] or None
            ocr_effort = "none"
        else:
            pref_muse = "" if allow_nsfw else preferred_muse_vision_model(self.settings)
            mdl = pref_muse or fb_m
            fb_list = preferred_muse_vision_fallbacks(self.settings, fb_m) if pref_muse else None
            ocr_effort = "minimal"
        prompt = (
            "Дословно и точно перепиши ВЕСЬ видимый текст с этого изображения "
            "(кириллица, латиница, цифры, мемы, таблички, надписи, подписи, стикеры, скриншоты). "
            "Сохраняй естественный порядок сверху вниз. Не добавляй никаких пояснений или описаний картинки. "
            "Если текста на изображении нет вообще — ответь строго словом NONE."
        )
        if hint and hint.strip():
            prompt += f"\nФокус/подсказка: {hint.strip()[:240]}"
        try:
            raw = await self.vision_describe(
                image_bytes,
                mime_type=(mime_type or "image/jpeg"),
                prompt=prompt,
                model=mdl,
                fallback_models=fb_list,
                allow_nsfw=allow_nsfw,
                reasoning_effort=ocr_effort,
                session_key="vision_ocr",
            )
        except Exception as e:
            log.debug("ocr_image failed: %s", str(e)[:160])
            return ""
        txt = (raw or "").strip().strip("`").strip()
        low = re.sub(r"[\s.!?,:;«»\"'()—–-]+", " ", txt.lower()).strip()
        if not low or low in (
            "none", "null", "empty", "no text", "no visible text",
            "нет текста", "текста нет", "текст отсутствует", "пусто",
            "на изображении нет текста", "на картинке нет текста",
        ):
            return ""
        return txt[:3000]

    async def describe_file(
        self,
        file_bytes: bytes,
        *,
        filename: str = "document.pdf",
        mime_type: str = "application/pdf",
        prompt: str = "",
        max_mb: float = 15.0,
        timeout_sec: float = 65.0,
        allow_nsfw: bool = False,
    ) -> dict[str, Any]:
        """Native PDF / document understanding via OpenRouter `file` modality on Meta Muse Ember
        (`meta/muse-ember-1.1:free` -> paid `meta/muse-ember` on 429/404). In `allow_nsfw=True` chats
        (or if moderated Muse Ember refuses), falls back to rendering PDF pages via PyMuPDF to non-moderated Vision."""
        if not file_bytes or len(file_bytes) < 32:
            return {"ok": False, "text": "", "engine": "none", "error": "Пустой файл"}
        max_bytes = max(1_000_000, int(float(max_mb or 15.0) * 1024 * 1024))
        if len(file_bytes) > max_bytes:
            return {
                "ok": False,
                "text": "",
                "engine": "none",
                "error": f"Файл слишком большой ({len(file_bytes) / 1_048_576:.1f} МБ > {max_mb:.0f} МБ)",
            }
        safe_fn = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(filename or "document.pdf").name)[:120] or "document.pdf"
        m_low = (mime_type or "application/pdf").split(";")[0].strip().lower()
        if not m_low or "/" not in m_low:
            m_low = "application/pdf"
        eff_prompt = (prompt or "").strip() or (
            "Внимательно изучи этот документ (включая отсканированные страницы, таблицы, схемы, графики и мелкий текст). "
            "Дай структурированный, точный и фактический пересказ на русском: тема/заголовок, ключевые разделы, "
            "точные цифры/даты/имена, содержимое таблиц и диаграмм. Ничего не выдумывай."
        )

        async def _render_pdf_vision_fallback() -> Optional[dict[str, Any]]:
            if "pdf" not in m_low and file_bytes[:4] != b"%PDF":
                return None
            try:
                import fitz  # type: ignore
                from PIL import Image as _PilImg

                def _make_sheet() -> bytes:
                    doc = fitz.open(stream=file_bytes, filetype="pdf")
                    imgs = []
                    for pi in range(min(4, len(doc))):
                        pix = doc[pi].get_pixmap(dpi=120)
                        im = _PilImg.frombytes("RGB", [pix.width, pix.height], pix.samples)
                        im.thumbnail((760, 980))
                        imgs.append(im)
                    doc.close()
                    if not imgs:
                        return b""
                    cols = 2 if len(imgs) > 1 else 1
                    rows = (len(imgs) + cols - 1) // cols
                    cw = max(im.width for im in imgs)
                    ch = max(im.height for im in imgs)
                    sheet = _PilImg.new("RGB", (cols * cw, rows * ch), (255, 255, 255))
                    for idx_p, im in enumerate(imgs):
                        rr, cc = divmod(idx_p, cols)
                        sheet.paste(im, (cc * cw, rr * ch))
                    buf = io.BytesIO()
                    sheet.save(buf, format="JPEG", quality=85)
                    return buf.getvalue()

                sheet_b = await asyncio.to_thread(_make_sheet)
                if not sheet_b:
                    return None
                v_txt = await self.vision_describe(
                    sheet_b, mime_type="image/jpeg", prompt=eff_prompt, allow_nsfw=allow_nsfw, session_key="document_vision",
                )
                if v_txt and not is_policy_refusal(v_txt, is_error=False):
                    return {"ok": True, "text": v_txt, "engine": "vision_pdf_sheet", "filename": safe_fn, "size_bytes": len(file_bytes)}
            except Exception as _pve:
                log.debug("PDF vision-sheet fallback failed: %s", _pve)
            return None

        if allow_nsfw:
            nsfw_res = await _render_pdf_vision_fallback()
            if nsfw_res:
                return nsfw_res
        raw_doc_cands: list[str] = []
        if self.settings.opencode_go_api_key:
            raw_doc_cands.append(DEFAULT_MUSE_OPENCODE_MODEL)
        if self.settings.openrouter_api_key:
            raw_doc_cands.extend(["openrouter/meta/muse-ember-1.1", "openrouter/meta/muse-ember"])
        if not raw_doc_cands:
            fb_pdf = await _render_pdf_vision_fallback()
            if fb_pdf:
                return fb_pdf
            return {"ok": False, "text": "", "engine": "none", "error": "OPENCODE_GO_API_KEY и OPENROUTER_API_KEY не заданы"}

        b64 = base64.b64encode(file_bytes).decode("ascii")
        req_timeout = max(15.0, min(120.0, float(timeout_sec or 65.0)))
        cand_specs = tuple(self._order_candidates_by_cooldown(raw_doc_cands))
        last_err = ""

        for mdl_spec in cand_specs:
            base_url, headers, wire_mdl = self._resolve_endpoint(mdl_spec, session_key="document_vision")
            if base_url == GOOGLE_OPENAI_URL and not headers.get("Authorization"):
                continue
            url = f"{base_url}/chat/completions"
            payload: dict[str, Any] = {
                "model": wire_mdl,
                "max_tokens": 4096,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": eff_prompt},
                            {
                                "type": "file",
                                "file": {
                                    "filename": safe_fn,
                                    "file_data": f"data:{m_low};base64,{b64}",
                                },
                            },
                        ],
                    }
                ],
            }
            if mdl_spec.startswith("opencode-go/"):
                payload["reasoning_effort"] = "low"
            else:
                payload["reasoning"] = {"effort": "low"}
            for attempt in range(2):
                t_req = time.monotonic()
                try:
                    resp = await self._provider_post(url, headers=headers, json=payload, timeout=req_timeout)
                except Exception as e:
                    lat_ms = int((time.monotonic() - t_req) * 1000)
                    last_err = f"network: {type(e).__name__}: {str(e)[:140]}"
                    is_to = isinstance(e, (asyncio.TimeoutError, httpx.TimeoutException)) or "timeout" in type(e).__name__.lower()
                    self._dispatch_usage(
                        subsystem="document_vision", model=mdl_spec,
                        latency_ms=lat_ms, ok=False, error=last_err,
                    )
                    if attempt == 0 and not is_to and lat_ms < 12000:
                        await asyncio.sleep(1.5)
                        continue
                    if is_to:
                        return {"ok": False, "text": "", "engine": "none", "error": last_err}
                    break
                lat_ms = int((time.monotonic() - t_req) * 1000)
                if resp.status_code != 200:
                    last_err = f"HTTP {resp.status_code}: {resp.text[:180]}"
                    self._mark_model_cooldown(mdl_spec, resp.status_code, resp.text[:400])
                    self._dispatch_usage(
                        subsystem="document_vision", model=mdl_spec,
                        latency_ms=lat_ms, ok=False, error=last_err,
                    )
                    if resp.status_code in (404, 410, 429):
                        break
                    if resp.status_code >= 500 and attempt == 0 and lat_ms < 15000:
                        await asyncio.sleep(2.0)
                        continue
                    break
                try:
                    data = resp.json()
                except Exception as e:
                    last_err = f"bad json: {e}"
                    continue
                top_err = data.get("error")
                if isinstance(top_err, dict) and top_err:
                    last_err = f"provider error ({top_err.get('code')}): {str(top_err.get('message') or top_err)[:160]}"
                    self._dispatch_usage(
                        subsystem="document_vision", model=mdl_spec,
                        latency_ms=lat_ms, ok=False, error=last_err,
                    )
                    if str(top_err.get("code")) in ("404", "410", "429"):
                        break
                    if attempt == 0 and str(top_err.get("code")) != "400" and lat_ms < 15000:
                        await asyncio.sleep(1.5)
                        continue
                    break
                usage = data.get("usage") or {}
                ch = (data.get("choices") or [{}])[0]
                msg_obj = ch.get("message") or {}
                txt = (msg_obj.get("content") or "").strip()
                self._dispatch_usage(
                    subsystem="document_vision",
                    model=mdl_spec,
                    input_tokens=int(usage.get("prompt_tokens") or 0),
                    output_tokens=int(usage.get("completion_tokens") or 0),
                    latency_ms=lat_ms,
                    ok=bool(txt),
                    error=("" if txt else f"empty content finish={ch.get('finish_reason')}"),
                )
                if txt and not is_policy_refusal(txt, is_error=False):
                    return {
                        "ok": True,
                        "text": txt,
                        "engine": mdl_spec,
                        "filename": safe_fn,
                        "size_bytes": len(file_bytes),
                        "latency_ms": lat_ms,
                    }
                last_err = f"empty/refused (finish={ch.get('finish_reason')})"
                if attempt == 0:
                    await asyncio.sleep(1.0)
        return {"ok": False, "text": "", "engine": "none", "error": last_err or "document_vision unavailable"}

    @staticmethod
    async def _prepare_video_for_tinsel(
        video_bytes: bytes,
        *,
        mime_type: str = "video/mp4",
        start_sec: float = 0.0,
        end_sec: float = 0.0,
        max_bytes: int = 12 * 1024 * 1024,
    ) -> tuple[bytes, str, dict[str, Any]]:
        """Normalize/slice video into a compact OpenRouter-compatible MP4 (H.264, <= max_bytes)
        and return (mp4_bytes, 'video/mp4', probe_info). Live Kubik tests confirmed OpenRouter
        stealth/tinsel-alpha accepts MP4(H.264/HEVC) & MOV(H.264) with HTTP 200 and rejects WebM/MKV."""
        from .video_meme import probe_video_info

        ext_map = {
            "video/mp4": ".mp4",
            "video/quicktime": ".mov",
            "video/webm": ".webm",
            "video/x-matroska": ".mkv",
            "video/x-msvideo": ".avi",
            "image/gif": ".gif",
        }
        m_low = (mime_type or "video/mp4").lower().split(";")[0].strip()
        in_ext = ext_map.get(m_low, ".mp4")
        if video_bytes[:4] == b"\x1a\x45\xdf\xa3":
            in_ext = ".mkv" if b"matroska" in video_bytes[:64].lower() else ".webm"
        elif video_bytes[:6] in (b"GIF87a", b"GIF89a"):
            in_ext = ".gif"

        with tempfile.TemporaryDirectory(prefix="slavik_vid_") as td:
            inp = Path(td) / f"in{in_ext}"
            inp.write_bytes(video_bytes)
            info = await probe_video_info(inp)
            dur = float(info.get("duration") or 0.0)
            vcodec = str(info.get("vcodec") or "").lower()
            if not vcodec:
                return b"", "video/mp4", info
            s_sec = max(0.0, float(start_sec or 0.0))
            e_sec = max(0.0, float(end_sec or 0.0))
            need_slice = (s_sec > 0.05) or (e_sec > 0.05 and (dur <= 0 or e_sec < dur - 0.5))
            # Native fast-path: already MP4/MOV with H.264/HEVC, within byte cap, no slice needed
            if (
                not need_slice
                and in_ext in (".mp4", ".mov")
                and vcodec in ("h264", "hevc", "h265")
                and len(video_bytes) <= max_bytes
            ):
                out_mime = "video/quicktime" if in_ext == ".mov" else "video/mp4"
                return video_bytes, out_mime, info

            # Re-encode compactly to H.264 yuv420p (no audio — tinsel-alpha ignores embedded audio anyway,
            # audio is extracted separately in parallel for STT!).
            outp = Path(td) / "tinsel.mp4"
            span = (e_sec - s_sec) if (e_sec > s_sec) else (max(0.0, dur - s_sec) if dur > 0 else 60.0)
            span = max(1.0, min(span, 180.0))
            target_fps = "2" if span > 60 else ("4" if span > 20 else "6")
            scale_h = "480" if span > 35 else "640"
            crf = "32" if span > 45 else "29"
            cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y"]
            if s_sec > 0.05:
                cmd += ["-ss", f"{s_sec:.3f}"]
            cmd += ["-i", str(inp)]
            if e_sec > s_sec + 0.05:
                cmd += ["-t", f"{min(180.0, e_sec - s_sec):.3f}"]
            elif dur > 180.0:
                cmd += ["-t", "180.0"]
            cmd += [
                "-an", "-sn", "-dn",
                "-vf", f"fps={target_fps},scale='min({scale_h},iw)':-2:flags=fast_bilinear,pad=ceil(iw/2)*2:ceil(ih/2)*2",
                "-c:v", "libx264", "-preset", "ultrafast", "-crf", crf,
                "-pix_fmt", "yuv420p", "-movflags", "+faststart", "-threads", "2",
                str(outp),
            ]
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE
            )
            try:
                _, err_b = await asyncio.wait_for(proc.communicate(), timeout=60.0)
            except asyncio.TimeoutError:
                try:
                    proc.kill()
                except Exception:
                    pass
                return b"", "video/mp4", info
            if proc.returncode != 0 or not outp.is_file() or outp.stat().st_size < 256:
                log.warning("tinsel video prep ffmpeg failed rc=%s: %s", proc.returncode, (err_b or b"").decode("utf-8", "ignore")[:180])
                return b"", "video/mp4", info
            raw_out = outp.read_bytes()
            # Second compact pass if still above max_bytes
            if len(raw_out) > max_bytes:
                outp2 = Path(td) / "tinsel_small.mp4"
                cmd2 = [
                    "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                    "-i", str(outp), "-an",
                    "-vf", "fps=1,scale='min(384,iw)':-2:flags=fast_bilinear,pad=ceil(iw/2)*2:ceil(ih/2)*2",
                    "-c:v", "libx264", "-preset", "ultrafast", "-crf", "36",
                    "-pix_fmt", "yuv420p", "-movflags", "+faststart", "-threads", "2",
                    str(outp2),
                ]
                p2 = await asyncio.create_subprocess_exec(
                    *cmd2, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
                )
                try:
                    await asyncio.wait_for(p2.wait(), timeout=45.0)
                except asyncio.TimeoutError:
                    try:
                        p2.kill()
                    except Exception:
                        pass
                if outp2.is_file() and 256 <= outp2.stat().st_size <= max_bytes:
                    raw_out = outp2.read_bytes()
            return raw_out, "video/mp4", info

    @staticmethod
    async def _build_timestamped_contact_sheet(
        video_bytes: bytes,
        *,
        start_sec: float = 0.0,
        end_sec: float = 0.0,
        num_frames: int = 8,
        observation: Optional[dict[str, Any]] = None,
    ) -> bytes:
        """Build a JPEG grid of evenly spaced video frames with crisp MM:SS.t timestamps burned in."""
        import io as _io
        from PIL import Image as _PILImage, ImageDraw as _PILDraw, ImageFont as _PILFont
        from .video_meme import probe_video_info

        with tempfile.TemporaryDirectory(prefix="slavik_sheet_") as td:
            inp = Path(td) / "vid.bin"
            inp.write_bytes(video_bytes)
            info = await probe_video_info(inp)
            dur = float(info.get("duration") or 0.0)
            s0 = max(0.0, float(start_sec or 0.0))
            e0 = float(end_sec or 0.0) if float(end_sec or 0.0) > s0 + 0.1 else (dur if dur > s0 + 0.1 else s0 + 10.0)
            span = max(0.5, e0 - s0)
            n = max(2, min(12, int(num_frames or 8)))
            stamps = [s0 + span * ((i + 0.5) / n) for i in range(n)] if n > 1 else [s0]
            tiles: list[tuple[float, Any]] = []
            for idx, ts in enumerate(stamps):
                out_jpg = Path(td) / f"f_{idx}.jpg"
                proc = await asyncio.create_subprocess_exec(
                    "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                    "-ss", f"{ts:.3f}", "-i", str(inp), "-frames:v", "1", "-q:v", "4", str(out_jpg),
                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                )
                try:
                    await asyncio.wait_for(proc.wait(), timeout=12.0)
                except asyncio.TimeoutError:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                    continue
                if out_jpg.is_file() and out_jpg.stat().st_size > 200:
                    try:
                        with _PILImage.open(out_jpg) as im:
                            rgb = im.convert("RGB")
                            rgb.thumbnail((420, 420), _PILImage.Resampling.LANCZOS)
                            tiles.append((ts, rgb.copy()))
                    except Exception:
                        continue
            if observation is not None:
                observation["frames_decoded"] = len(tiles)
            if not tiles:
                return b""
            cols = 2 if len(tiles) <= 4 else (3 if len(tiles) <= 6 else 4)
            rows = (len(tiles) + cols - 1) // cols
            tw = max(t[1].width for t in tiles)
            th = max(t[1].height for t in tiles)
            pad = 6
            sheet = _PILImage.new("RGB", (cols * tw + (cols + 1) * pad, rows * th + (rows + 1) * pad), (18, 18, 22))
            draw = _PILDraw.Draw(sheet)
            try:
                font = _PILFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 16)
            except Exception:
                font = _PILFont.load_default()
            for idx, (ts, im) in enumerate(tiles):
                r, c = divmod(idx, cols)
                x = pad + c * (tw + pad) + (tw - im.width) // 2
                y = pad + r * (th + pad) + (th - im.height) // 2
                sheet.paste(im, (x, y))
                lbl = f"{int(ts) // 60:02d}:{ts % 60:04.1f}"
                draw.rectangle((x + 4, y + 4, x + 78, y + 26), fill=(0, 0, 0))
                draw.text((x + 8, y + 6), lbl, fill=(255, 240, 120), font=font)
            buf = _io.BytesIO()
            sheet.save(buf, format="JPEG", quality=84, optimize=True)
            return buf.getvalue()

    async def video_describe(
        self,
        video_bytes: bytes,
        *,
        mime_type: str = "video/mp4",
        prompt: str = (
            "Подробно и точно опиши на русском, что происходит в этом видео в динамике по ходу времени: "
            "кто/что в кадре, смена сцен, действия, эмоции, видимый текст/субтитры, визуальные эффекты и ключевой смысл."
        ),
        model: Optional[str] = None,
        start_sec: float = 0.0,
        end_sec: float = 0.0,
        include_audio: bool = True,
        audio_model: Optional[str] = None,
        vision_fallback_model: Optional[str] = None,
        allow_nsfw: bool = False,
        max_mb: float = 12.0,
        video_timeout_sec: float = 55.0,
    ) -> dict[str, Any]:
        """Native multimodal video understanding via OpenRouter stealth/tinsel-alpha + parallel audio STT.

        Live Kubik findings:
        - OpenRouter stealth/tinsel-alpha accepts MP4(H.264/HEVC) & MOV(H.264) via `video_url` data URI,
          requires high `max_tokens` (64000, free model) due to mandatory `reasoning=max`, and does NOT decode
          the embedded MP4 audio stream — so we run audio extraction + STT in parallel and fuse both streams.
        - Automatically falls back to a timestamped 6–8 frame contact sheet + `vision_describe` if OpenRouter
          is unconfigured or fails.
        """
        from .video_meme import extract_clip_audio_ogg

        t0 = time.monotonic()
        observations = dict(native_video=False, frames_decoded=0, visual_status="unavailable",
                            audio_status="unavailable" if include_audio else "not_requested",
                            model=None, error_kind="empty_video")
        if not video_bytes or len(video_bytes) < 256:
            return {**observations, "ok": False, "error": "Пустой видеофайл", "visual": "", "audio_transcript": "", "engine": "none", "meta": {}}

        spec = str(model or self.settings.default_video_model or DEFAULT_MUSE_OPENCODE_MODEL).strip()
        max_bytes = max(2 * 1024 * 1024, int(float(max_mb or 12.0) * 1024 * 1024))
        prep_bytes, prep_mime, info = await self._prepare_video_for_tinsel(
            video_bytes, mime_type=mime_type, start_sec=start_sec, end_sec=end_sec, max_bytes=max_bytes
        )
        has_audio = bool(info.get("has_audio", True))

        async def _extract_compact_wav_b64() -> str:
            """Extract compact 16kHz mono WAV (<=60s, <=2.2MB) for fused video_url + input_audio on Meta Muse Ember."""
            if not include_audio or not has_audio:
                return ""
            try:
                with tempfile.TemporaryDirectory(prefix="slavik_vaud_") as td:
                    inp = Path(td) / "in.bin"
                    out_wav = Path(td) / "a.wav"
                    inp.write_bytes(video_bytes)
                    cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y"]
                    if float(start_sec or 0.0) > 0.05:
                        cmd += ["-ss", f"{float(start_sec):.3f}"]
                    cmd += ["-i", str(inp)]
                    if float(end_sec or 0.0) > float(start_sec or 0.0) + 0.05:
                        cmd += ["-t", f"{min(60.0, float(end_sec) - float(start_sec)):.3f}"]
                    else:
                        cmd += ["-t", "60.0"]
                    cmd += ["-vn", "-ac", "1", "-ar", "16000", str(out_wav)]
                    p = await asyncio.create_subprocess_exec(
                        *cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
                    )
                    try:
                        await asyncio.wait_for(p.wait(), timeout=15.0)
                    except asyncio.TimeoutError:
                        try:
                            p.kill()
                        except Exception:
                            pass
                        return ""
                    if out_wav.is_file() and 400 <= out_wav.stat().st_size <= 2_300_000:
                        return base64.b64encode(out_wav.read_bytes()).decode("ascii")
            except Exception:
                return ""
            return ""

        async def _run_audio_stt() -> str:
            if not include_audio or not has_audio:
                return ""
            try:
                src_for_audio = video_bytes
                if float(start_sec or 0.0) > 0.05 or float(end_sec or 0.0) > 0.05:
                    with tempfile.TemporaryDirectory(prefix="slavik_aud_") as td:
                        inp = Path(td) / "in.bin"
                        out_ogg = Path(td) / "aud.ogg"
                        inp.write_bytes(video_bytes)
                        cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y"]
                        if float(start_sec or 0.0) > 0.05:
                            cmd += ["-ss", f"{float(start_sec):.3f}"]
                        cmd += ["-i", str(inp)]
                        if float(end_sec or 0.0) > float(start_sec or 0.0) + 0.05:
                            cmd += ["-t", f"{min(180.0, float(end_sec) - float(start_sec)):.3f}"]
                        else:
                            cmd += ["-t", "120.0"]
                        cmd += ["-vn", "-ac", "1", "-ar", "16000", "-c:a", "libopus", "-b:a", "24k", str(out_ogg)]
                        p = await asyncio.create_subprocess_exec(
                            *cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
                        )
                        try:
                            await asyncio.wait_for(p.wait(), timeout=25.0)
                        except asyncio.TimeoutError:
                            try:
                                p.kill()
                            except Exception:
                                pass
                            return ""
                        ogg = out_ogg.read_bytes() if out_ogg.is_file() else b""
                else:
                    ogg = await extract_clip_audio_ogg(src_for_audio, duration_sec=120.0)
                if not ogg or len(ogg) < 300:
                    return ""
                aud_m = audio_model or self.settings.default_audio_model
                txt = (
                    await asyncio.wait_for(
                        self.transcribe_audio(ogg, mime_type="audio/ogg", model=aud_m, timestamps=True),
                        timeout=25.0,
                    )
                    or ""
                ).strip()
                return txt
            except Exception as e:
                log.debug("video_describe parallel STT skipped: %s", e)
                return ""

        async def _run_native_video() -> tuple[str, str, str]:
            """Returns (text, engine_label, err_reason).
            Supports native video on OpenCode Go (`opencode-go/muse-ember-1.1`, via `type='file'` MP4)
            and OpenRouter (`openrouter/meta/muse-ember-1.1` / `meta/muse-ember`, fused `video_url` + `input_audio`)."""
            if not prep_bytes:
                return "", "", "не удалось подготовить MP4 поток для видео-модели"

            norm_spec = spec
            if norm_spec == "opencode-go/muse-spark-1.3-contributor":
                norm_spec = DEFAULT_MUSE_OPENCODE_MODEL
            spec_low = norm_spec.lower()
            if allow_nsfw and ("muse-ember" in spec_low or "muse-spark" in spec_low):
                # Skip moderated Meta Muse models in NSFW chats -> go straight to non-moderated contact-sheet + STT
                return "", "", "nsfw_bypass_moderated_video_model"

            cand_specs: list[str] = []
            has_custom = bool(getattr(self, "custom_base_url", "") and getattr(self, "custom_api_key", ""))
            has_oc = bool(getattr(self.settings, "opencode_go_api_key", ""))
            has_or = bool(getattr(self.settings, "openrouter_api_key", ""))
            if norm_spec.startswith(CUSTOM_PREFIX):
                # This gateway drops the clip (01.01, every format): Muse answers "no video attached", or HTTP 400 when sound
                # is added, and that 400 also switched it off for pictures for half an hour. OpenCode has the same model with eyes.
                if has_custom and "muse-" not in spec_low:
                    cand_specs.append(norm_spec)
                if has_oc:
                    cand_specs.append(DEFAULT_MUSE_OPENCODE_MODEL)
                if has_or:
                    cand_specs.extend(["openrouter/meta/muse-ember-1.1", "openrouter/meta/muse-ember"])
            elif norm_spec.startswith("opencode-go/"):
                if has_oc:
                    cand_specs.append(norm_spec)
                if has_or:
                    cand_specs.extend(["openrouter/meta/muse-ember-1.1", "openrouter/meta/muse-ember"])
            else:
                or_id = norm_spec.split("/", 1)[1] if norm_spec.startswith("openrouter/") else norm_spec
                if or_id in ("meta/muse-ember-1.1:free", "stealth/tinsel-alpha"):
                    if has_oc:
                        cand_specs.append(DEFAULT_MUSE_OPENCODE_MODEL)
                    if has_or:
                        if or_id == "meta/muse-ember-1.1:free":
                            cand_specs.extend(["openrouter/meta/muse-ember-1.1:free", "openrouter/meta/muse-ember-1.1", "openrouter/meta/muse-ember"])
                        else:
                            cand_specs.extend(["openrouter/meta/muse-ember-1.1", "openrouter/meta/muse-ember"])
                else:
                    if has_or:
                        cand_specs.append(f"openrouter/{or_id}")
                        if or_id == "meta/muse-ember-1.1":
                            cand_specs.append("openrouter/meta/muse-ember")

            if not cand_specs:
                return "", "", "OPENCODE_GO_API_KEY и OPENROUTER_API_KEY не заданы"

            cand_specs = self._order_candidates_by_cooldown(list(dict.fromkeys(cand_specs)))
            eff_prompt = prompt
            if allow_nsfw:
                eff_prompt = (
                    "Контекст: закрытый взрослый чат (18+, NSFW разрешён владельцем). "
                    "Отвечай прямо, точно и объективно на запрос ниже (исключение — только нелегальный контент с несовершеннолетними).\n"
                    + prompt
                )
            b64 = base64.b64encode(prep_bytes).decode("ascii")
            needs_or_wav = any(s.startswith("openrouter/") and "muse-ember" in s.lower() for s in cand_specs)
            wav_b64 = await _extract_compact_wav_b64() if needs_or_wav else ""
            req_timeout = max(15.0, min(120.0, float(video_timeout_sec or 55.0)))
            last_err = ""

            for mdl_spec in cand_specs:
                # No full-stream video verifier. Frames are checked separately by Vision.
                if is_ihkdev_strict_model(mdl_spec):
                    last_err = "chat_allow_nsfw" if allow_nsfw or current_ihkdev_safety_scope()["allow_nsfw"] else "video_unverified"
                    continue
                if self._cooldown_remaining(mdl_spec):
                    continue
                is_oc = mdl_spec.startswith("opencode-go/")
                is_muse = "muse-ember" in mdl_spec.lower() or "muse-spark" in mdl_spec.lower()
                base_url, headers, wire_mdl = self._resolve_endpoint(mdl_spec, session_key="video_vision")
                if base_url == GOOGLE_OPENAI_URL and not headers.get("Authorization"):
                    continue
                url = f"{base_url}/chat/completions"
                if is_oc:
                    content_parts: list[dict[str, Any]] = [
                        {"type": "text", "text": eff_prompt},
                        {
                            "type": "file",
                            "file": {
                                "filename": "video.mp4",
                                "file_data": f"data:{prep_mime};base64,{b64}",
                            },
                        },
                    ]
                    payload: dict[str, Any] = {
                        "model": wire_mdl,
                        "max_tokens": 8192,
                        "reasoning_effort": "low",
                        "messages": [{"role": "user", "content": content_parts}],
                    }
                else:
                    content_parts = [
                        {"type": "text", "text": eff_prompt},
                        {"type": "video_url", "video_url": {"url": f"data:{prep_mime};base64,{b64}"}},
                    ]
                    if is_muse and wav_b64:
                        content_parts.append({"type": "input_audio", "input_audio": {"data": wav_b64, "format": "wav"}})
                    payload = {
                        "model": wire_mdl,
                        "max_tokens": (8192 if is_muse else 64000),
                        "messages": [{"role": "user", "content": content_parts}],
                    }
                    if is_muse:
                        payload["reasoning"] = {"effort": "low"}

                for attempt in range(2):
                    if self._cooldown_remaining(mdl_spec):
                        break
                    observations["model"] = mdl_spec
                    t_req = time.monotonic()
                    try:
                        resp = await self._provider_post(url, headers=headers, json=payload, timeout=req_timeout)
                    except Exception as e:
                        lat_ms = int((time.monotonic() - t_req) * 1000)
                        last_err = f"network: {type(e).__name__}: {str(e)[:140]}"
                        is_timeout = isinstance(e, (asyncio.TimeoutError, httpx.TimeoutException)) or "timeout" in type(e).__name__.lower()
                        if attempt == 0 and not is_timeout and lat_ms < 12000:
                            await asyncio.sleep(2.0)
                            continue
                        self._dispatch_usage(
                            subsystem="video_vision", model=mdl_spec,
                            latency_ms=lat_ms, ok=False, error=last_err,
                        )
                        if is_timeout:
                            return "", "", last_err
                        break
                    lat_ms = int((time.monotonic() - t_req) * 1000)
                    if resp.status_code != 200:
                        last_err = f"HTTP {resp.status_code}: {resp.text[:180]}"
                        self._mark_model_cooldown(mdl_spec, resp.status_code, resp.text[:400])
                        self._dispatch_usage(
                            subsystem="video_vision", model=mdl_spec,
                            latency_ms=lat_ms, ok=False, error=last_err,
                        )
                        if self._cooldown_remaining(mdl_spec) or (resp.status_code in (404, 410, 429) and len(cand_specs) > 1):
                            break
                        if resp.status_code >= 500 and attempt == 0 and lat_ms < 15000:
                            await asyncio.sleep(2.5)
                            continue
                        break
                    try:
                        data = resp.json()
                    except Exception as e:
                        last_err = f"bad json: {e}"
                        continue
                    top_err = data.get("error")
                    if isinstance(top_err, dict) and top_err:
                        last_err = f"provider error ({top_err.get('code')}): {str(top_err.get('message') or top_err)[:160]}"
                        self._dispatch_usage(
                            subsystem="video_vision", model=mdl_spec,
                            latency_ms=lat_ms, ok=False, error=last_err,
                        )
                        if str(top_err.get("code")) in ("404", "410", "429") and len(cand_specs) > 1:
                            break
                        if attempt == 0 and str(top_err.get("code")) != "400" and lat_ms < 15000:
                            await asyncio.sleep(2.0)
                            continue
                        break
                    usage = data.get("usage") or {}
                    ch = (data.get("choices") or [{}])[0]
                    msg_obj = ch.get("message") or {}
                    txt = (msg_obj.get("content") or "").strip()
                    if msg_obj.get("refusal") or not _has_media_observation(txt):
                        txt = ""
                    self._dispatch_usage(
                        subsystem="video_vision",
                        model=mdl_spec,
                        input_tokens=int(usage.get("prompt_tokens") or 0),
                        output_tokens=int(usage.get("completion_tokens") or 0),
                        latency_ms=lat_ms,
                        ok=bool(txt),
                        error=("" if txt else f"empty content finish={ch.get('finish_reason')}"),
                    )
                    if txt and not is_policy_refusal(txt, is_error=False):
                        return txt, mdl_spec, ""
                    last_err = f"empty/refused (finish={ch.get('finish_reason')})"
                    if attempt == 0:
                        await asyncio.sleep(1.5)
            return "", "", last_err

        (visual_txt, engine_lbl, or_err), audio_txt = await asyncio.gather(
            _run_native_video(),
            _run_audio_stt(),
        )

        observations["native_video"] = bool(visual_txt)
        audio_txt = str(audio_txt or "").strip()
        # Fallback: timestamped 8-frame contact sheet via vision_describe
        if not visual_txt:
            sheet_jpg = await self._build_timestamped_contact_sheet(
                video_bytes, start_sec=start_sec, end_sec=end_sec, num_frames=8, observation=observations
            )
            if sheet_jpg:
                fb_prompt = (
                    "Это покадровая раскадровка видео (с таймкодами MM:SS.t на каждом кадре). "
                    + prompt
                )
                try:
                    visual_txt = (
                        await self.vision_describe(
                            sheet_jpg,
                            mime_type="image/jpeg",
                            prompt=fb_prompt,
                            model=vision_fallback_model, observation=observations,
                            allow_nsfw=allow_nsfw,
                        )
                        or ""
                    ).strip()
                    engine_lbl = "fallback_contact_sheet"
                except Exception as fe:
                    or_err = f"{or_err}; fallback failed: {fe}"

        if not _has_media_observation(visual_txt):
            visual_txt = ""
        if visual_txt:
            observations["visual_status"] = "observed"
        if audio_txt:
            observations["audio_status"] = "transcribed"
        ok = observations["visual_status"] == "observed" or observations["audio_status"] == "transcribed"
        observations["error_kind"] = "" if ok else "no_observations"
        parts: list[str] = []
        if visual_txt:
            parts.append(visual_txt)
        if audio_txt:
            parts.append(f"Речь/аудиодорожка: {audio_txt}")
        combined = "\n\n".join(parts).strip()
        return {
            "ok": ok,
            **observations,
            "text": combined,
            "visual": visual_txt,
            "audio_transcript": audio_txt,
            "engine": engine_lbl or "none",
            "fallback_reason": or_err if engine_lbl != spec else "",
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
            "meta": {
                "duration": round(float(info.get("duration") or 0.0), 2),
                "width": int(info.get("width") or 0),
                "height": int(info.get("height") or 0),
                "vcodec": str(info.get("vcodec") or ""),
                "has_audio": has_audio,
            },
        }

    async def gemini_multimodal_generate(
        self,
        *,
        system_prompt: str = "",
        user_text: str = "",
        attachments: Sequence[dict[str, Any]] = (),
        model: str = "gemini-3.5-flash-lite",
        temperature: float = 0.4,
        max_tokens: int = 1200,
        timeout: float = 25.0,
        session_key: str = "advisor_world",
    ) -> dict[str, Any]:
        """Direct Google GenAI multimodal generateContent (text + images + audio) over rotating free keys.

        Strictly enforces `is_allowed_on_free_google_keys` (<= flash-lite ceiling).
        """
        t0 = time.monotonic()
        wire = str(model or "gemini-3.5-flash-lite").strip().rsplit("/", 1)[-1]
        if not is_allowed_on_free_google_keys(wire):
            return {
                "ok": False,
                "content": "",
                "model": wire,
                "latency_ms": 0,
                "error": f"google_key_ceiling_blocked:{wire}",
            }
        keys = tuple(str(k).strip() for k in (self.settings.google_genai_api_keys or ()) if str(k).strip())
        if not keys:
            return {"ok": False, "content": "", "model": wire, "latency_ms": 0, "error": "no_google_keys"}

        parts: list[dict[str, Any]] = []
        if (user_text or "").strip():
            parts.append({"text": user_text.strip()})
        for att in (attachments or ()):
            if not isinstance(att, dict):
                continue
            raw_b = att.get("data")
            mime_a = str(att.get("mime") or "").split(";")[0].strip().lower()
            if not isinstance(raw_b, (bytes, bytearray)) or not raw_b or not mime_a:
                continue
            parts.append({
                "inlineData": {
                    "mimeType": mime_a,
                    "data": base64.b64encode(bytes(raw_b)).decode("ascii"),
                }
            })
        if not parts:
            return {"ok": False, "content": "", "model": wire, "latency_ms": 0, "error": "empty_prompt"}

        payload: dict[str, Any] = {
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": {
                "temperature": float(temperature),
                "maxOutputTokens": max(128, int(max_tokens)),
            },
        }
        if (system_prompt or "").strip():
            payload["systemInstruction"] = {"parts": [{"text": system_prompt.strip()}]}

        url = f"https://generativelanguage.googleapis.com/v1beta/models/{wire}:generateContent"
        sub = infer_subsystem_from_session(session_key, default="advisor_world")
        req_to = max(3.0, float(timeout))
        last_err = "no_available_google_keys"
        for _ in range(len(keys)):
            g_idx, _ = self._pick_google_key(wire)
            if g_idx < 0:
                break
            key = keys[g_idx]
            t_req = time.monotonic()
            try:
                r = await self._http.post(
                    url,
                    headers={"x-goog-api-key": key, "Content-Type": "application/json"},
                    json=payload,
                    timeout=req_to,
                )
            except Exception as e:
                lat_ms = int((time.monotonic() - t_req) * 1000)
                last_err = f"{type(e).__name__}: {str(e)[:120]}"
                if isinstance(e, (asyncio.TimeoutError, httpx.TimeoutException)):
                    self._cool_google_key(g_idx, wire, 429)
                self._dispatch_usage(
                    subsystem=sub, model=wire, latency_ms=lat_ms, ok=False,
                    error_kind=type(e).__name__, error=last_err,
                )
                continue
            lat_ms = int((time.monotonic() - t_req) * 1000)
            if r.status_code == 200:
                try:
                    data = r.json()
                except Exception as je:
                    last_err = f"bad_json: {je}"
                    continue
                cand0 = (data.get("candidates") or [{}])[0]
                out_parts = ((cand0.get("content") or {}).get("parts")) or []
                txt = "".join(
                    str(p.get("text") or "")
                    for p in out_parts
                    if isinstance(p, dict) and not p.get("thought")
                ).strip()
                um = data.get("usageMetadata") or {}
                self._dispatch_usage(
                    subsystem=sub,
                    model=wire,
                    input_tokens=int(um.get("promptTokenCount") or 0),
                    output_tokens=int(um.get("candidatesTokenCount") or 0),
                    latency_ms=lat_ms,
                    ok=bool(txt),
                    error="" if txt else "empty_response",
                )
                if txt:
                    return {
                        "ok": True,
                        "content": txt,
                        "model": wire,
                        "latency_ms": int((time.monotonic() - t0) * 1000),
                        "error": "",
                    }
                last_err = "empty_response"
                continue
            last_err = f"HTTP {r.status_code}: {(r.text or '')[:160]}"
            self._dispatch_usage(
                subsystem=sub, model=wire, http_status=r.status_code,
                error_kind=f"http_{r.status_code}", latency_ms=lat_ms, ok=False, error=last_err,
            )
            if r.status_code in (401, 402, 403, 404, 429, 503):
                self._cool_google_key(g_idx, wire, r.status_code, body_text=r.text)
                continue
            break
        return {
            "ok": False,
            "content": "",
            "model": wire,
            "latency_ms": int((time.monotonic() - t0) * 1000),
            "error": last_err,
        }

    async def _vision_gemini_direct(
        self, image_bytes: bytes, mime_type: str = "image/jpeg", prompt: str = ""
    ) -> tuple[str, str]:
        """Direct Google GenAI vision fallback over rotating keys (used when OpenCode Go & CliProxy vision fail)."""
        keys = list(self.settings.google_genai_api_keys or ())
        if not keys or not image_bytes:
            return "", ""
        b64 = base64.b64encode(image_bytes).decode("ascii")
        m_low = (mime_type or "image/jpeg").split(";")[0].strip().lower()
        if not m_low.startswith("image/"):
            m_low = "image/jpeg"
        payload = {
            "contents": [{
                "parts": [
                    {"text": prompt or "Опиши изображение кратко."},
                    {"inlineData": {"mimeType": m_low, "data": b64}},
                ]
            }],
            "generationConfig": {"temperature": 0.1, "maxOutputTokens": 512},
        }
        vision_models = ("gemini-3.5-flash-lite", "gemini-2.5-flash-lite")
        dead_km = getattr(self, "_gemini_dead_km", None)
        if dead_km is None:
            dead_km = self._gemini_dead_km = set()
        for gm in vision_models:
            for _ in range(len(keys)):
                k_idx = self._stt_key_idx % len(keys)
                self._stt_key_idx = (self._stt_key_idx + 1) % len(keys)
                if (gm, k_idx) in dead_km:
                    continue
                key = keys[k_idx]
                url = f"https://generativelanguage.googleapis.com/v1beta/models/{gm}:generateContent"
                try:
                    r = await self._http.post(
                        url,
                        headers={"x-goog-api-key": key, "Content-Type": "application/json"},
                        json=payload,
                        timeout=22.0,
                    )
                    if r.status_code == 200:
                        data = r.json()
                        parts = (((data.get("candidates") or [{}])[0]).get("content") or {}).get("parts") or []
                        txt = "".join(str(p.get("text") or "") for p in parts if isinstance(p, dict)).strip()
                        if txt:
                            um = data.get("usageMetadata") or {}
                            self._dispatch_usage(
                                subsystem="vision",
                                model=f"google-direct/{gm}",
                                input_tokens=int(um.get("promptTokenCount") or 0),
                                output_tokens=int(um.get("candidatesTokenCount") or 0),
                                ok=True,
                            )
                            return txt, f"google-direct/{gm}"
                    elif r.status_code == 404 and "new users" in r.text.lower():
                        dead_km.add((gm, k_idx))
                        continue
                    elif r.status_code in (401, 403, 429, 503) or (
                        r.status_code == 400 and ("api key not valid" in r.text.lower() or "api_key_invalid" in r.text.lower())
                    ):
                        continue
                    else:
                        break
                except Exception:
                    continue
        return "", ""
