"""LLMClient layer: LLMImages (extracted from llm.py in v40.5 W3)."""
from __future__ import annotations

from .llm_base import (
    Any,
    CUSTOM_PREFIX,
    CapacityExceeded,
    GOOGLE_OPENAI_URL,
    ImageModelSafetyRefusal,
    MUSE_IMAGE_SPEC,
    Optional,
    ReferencePlan,
    Sequence,
    _aspect_ratio_to_openai_size,
    _detect_image_safety_refusal,
    _infer_aspect_ratio_from_bytes,
    _insert_substitutes,
    _normalize_aspect_ratio,
    _normalize_ref_image,
    _validate_decoded_image,
    asyncio,
    base64,
    current_ihkdev_safety_scope,
    httpx,
    image_profile,
    io,
    is_ihkdev_strict_model,
    log,
    re,
    time,
)
from .image_utils import canvas_words
from .llm_vision import LLMVision


class LLMImages(LLMVision):
    async def generate_image(
        self,
        prompt: str,
        ref_images: Optional[list[tuple[bytes, str]]] = None,
        model: Optional[str] = None,
        allow_nsfw: bool = False,
        *,
        aspect_ratio: str = "",
        quality: str = "high",
        input_fidelity: str = "high",
        complexity: str = "",
        edit_mode: bool = False,
        transparent_bg: bool = False,
        reference_plan: Optional[ReferencePlan] = None,
        size: str = "",
        mask_bytes: Optional[bytes] = None,
        edit_box: Optional[Sequence[float]] = None,
        meta_out: Optional[dict[str, Any]] = None,
    ) -> tuple[bytes, str]:
        from . import llm as _facade

        telemetry = meta_out if meta_out is not None else {}
        telemetry.update(mask_requested=mask_bytes is not None or edit_box is not None,
                         mask_applied=False, mask_rejected_by_provider=False,
                         rejected_parameters=[], fallback_history=[])

        def note_retry(candidate, dropped, rejected=None):
            if rejected and rejected not in telemetry["rejected_parameters"]:
                telemetry["rejected_parameters"].append(rejected)
            if rejected == "mask":
                telemetry["mask_rejected_by_provider"] = True
            telemetry["fallback_history"].append(dict(model=candidate, http_status=400,
                                                      rejected=rejected, dropped=sorted(dropped)))

        if reference_plan is not None:
            edit_mode = edit_mode or reference_plan.edit_mode
            if edit_mode and not reference_plan.edit_mode:
                reference_plan = ReferencePlan(reference_plan.items, edit_mode=True, pack=reference_plan.pack)
        mdl = (model or self.settings.default_image_model or "gpt-image-2.6").strip()
        # Embro v36.7 routing: creative new scenes run on GPT Image 2 (`gpt-image-2` / `custom/gpt-image-2`),
        # while explicit image edits (`edit_mode=True`) promote GPT Image 2 -> `gpt-image-2.6` (with ikhdev fallback).
        if edit_mode and mdl.lower() in ("gpt-image-2", "custom/gpt-image-2"):
            mdl = "gpt-image-2.6"
        # Rely strictly on the image-generation model's own built-in safety filters (no local regex/suffix gate).
        t0_img = time.monotonic()
        norm_ar = _normalize_aspect_ratio(aspect_ratio)
        from .reference_boards import aligned_edit_mask
        _aspect_ratio_to_openai_size(norm_ar, edit_mode=edit_mode, size=size)  # a malformed size fails before any call
        # Some gateways read the canvas from the text only, so the asked ratio goes both as words and as the `size` field.
        safe_prompt = "\n".join(filter(None, (canvas_words(norm_ar, size), prompt.strip())))

        def _size_for(cand: str) -> str:
            return _aspect_ratio_to_openai_size(norm_ar, edit_mode=edit_mode, size=size, real_ratio="gpt-image-2" in cand.lower())

        qual_val = (quality or "high").strip().lower()
        if qual_val not in ("low", "medium", "high", "xhigh", "max", "auto"):
            qual_val = "high"
        fid_val = (input_fidelity or "high").strip().lower()
        if fid_val not in ("low", "high"):
            fid_val = "high"
        comp_val = (complexity or "").strip().lower()
        if comp_val not in ("low", "medium", "high"):
            comp_val = ""

        plan = reference_plan or ReferencePlan.from_images(ref_images or [], edit_mode=edit_mode)
        if (mask_bytes is not None or edit_box is not None) and not (edit_mode and plan.items):
            raise ValueError("mask requires edit_mode and a base image")
        if mask_bytes is not None and edit_box is not None:
            raise ValueError("mask and edit_box are mutually exclusive")
        norm_refs = []
        packed_meta = {}
        packed_prompt = safe_prompt
        route_mask = None
        mask_applied = False
        actual_size = ""
        prepared_layout = None
        img_aup_checked = False

        async def _prepare(cand):
            nonlocal norm_refs, packed_meta, packed_prompt, route_mask, prepared_layout, img_aup_checked
            if cand.startswith("muse/"):
                endpoint, wire = "muse", cand
            else:
                endpoint, _, wire = self._resolve_endpoint(cand, session_key="art_gen")
            profile = image_profile(endpoint, wire)
            if (edit_box is not None or mask_bytes is not None) and not profile.supports_mask:
                raise ValueError(f"mask_unsupported:{cand}")
            layout_key = (profile.max_inputs, profile.max_payload_bytes, profile.supports_mask)
            if prepared_layout == layout_key:
                return
            prepared_layout = None
            physical, packed_prompt, packed_meta = await asyncio.to_thread(plan.render, profile, safe_prompt)
            norm_refs = []
            for raw, mime in physical:
                if not raw:
                    raise ValueError("unavailable: empty reference")
                norm_refs.append(await asyncio.to_thread(_normalize_ref_image, raw, mime))
            route_mask = None
            if edit_box is not None or mask_bytes is not None:
                route_mask = await asyncio.to_thread(aligned_edit_mask, physical[0][0], norm_refs[0][0], edit_box, mask_bytes)
            payload_bytes = sum(len(raw) for raw, _, _ in norm_refs) + len(route_mask or b"")
            if payload_bytes > profile.max_payload_bytes:
                raise CapacityExceeded(profile, payload_bytes, profile.max_payload_bytes, "bytes")
            prepared_layout = layout_key
            img_aup_checked = False

        def _record_meta(actual_model: str, *, used_refs: bool, degraded_no_refs: bool = False) -> None:
            if isinstance(meta_out, dict):
                meta_out.update(packed_meta, mask_applied=mask_applied, size=actual_size)
                meta_out["actual_model"] = str(actual_model or mdl)
                meta_out["used_refs"] = bool(used_refs)
                meta_out["degraded_no_refs"] = bool(degraded_no_refs)

        if mdl.startswith("muse/"):
            await _prepare(mdl)
            res_m = await self._generate_image_muse(packed_prompt, norm_refs, norm_ar, t0_img, edit_mode=edit_mode)
            _record_meta(mdl, used_refs=bool(norm_refs))
            return res_m

        def _decoded_image_size(raw_bytes: bytes, fallback_size: str) -> str:
            try:
                from PIL import Image as _PILImg
                with _PILImg.open(io.BytesIO(raw_bytes)) as _im:
                    return f"{_im.width}x{_im.height}"
            except Exception:
                return fallback_size

        def _rejected_field(response, body):
            error = body.get("error") if isinstance(body, dict) else None
            if isinstance(error, dict) and error.get("param"):
                return str(error["param"]).lower()
            fields = re.findall("[a-z]+", (response.text or "").lower())
            return next((name for name in fields if name in ("mask", "size")), None)

        def _is_retryable_status(code: int) -> bool:
            return code in (500, 502, 503, 504)

        async def _call_gemini_image(cand_mdl: str, prm: str, refs_n: list[tuple[bytes, str, str]]) -> Optional[tuple[bytes, str]]:
            base_url, headers, wire_mdl = self._resolve_endpoint(cand_mdl, session_key="art_gen")
            if base_url == GOOGLE_OPENAI_URL and not headers.get("Authorization"):
                return None
            content: list[dict[str, Any]] = [{"type": "text", "text": prm}]
            for rb, rm, _rext in refs_n:
                b64 = base64.b64encode(rb).decode("ascii")
                content.append({"type": "image_url", "image_url": {"url": f"data:{rm};base64,{b64}"}})
            body: dict[str, Any] = {
                "model": wire_mdl,
                "messages": [{"role": "user", "content": content}],
                "modalities": ["image", "text"],
            }
            if norm_ar and norm_ar != "auto":
                body["image_config"] = {"aspect_ratio": norm_ar}

            for attempt in range(2):
                try:
                    r = await self._provider_post(
                        f"{base_url}/chat/completions",
                        headers=headers,
                        json=body,
                        timeout=httpx.Timeout(180.0, connect=15.0),
                    )
                    rj: Optional[dict[str, Any]] = None
                    try:
                        rj = r.json()
                    except Exception:
                        rj = None
                    ref_reason = _detect_image_safety_refusal(
                        status_code=r.status_code, body_text=(r.text or "")[:600], payload=rj
                    )
                    if ref_reason:
                        log.warning("Image model %s safety refusal (refs=%d): %s", cand_mdl, len(refs_n), ref_reason)
                        self._dispatch_usage(
                            subsystem="art", model=cand_mdl,
                            latency_ms=int((time.monotonic() - t0_img) * 1000),
                            ok=False, error="image_model_safety_refusal",
                        )
                        raise ImageModelSafetyRefusal(
                            f"Модель генерации ({cand_mdl}) отклонила запрос своим фильтром безопасности ({ref_reason[:120]})"
                        )
                    if r.status_code == 400 and "image_config" in body:
                        body.pop("image_config", None)
                        continue
                    if r.is_success and isinstance(rj, dict):
                        parsed = await self._extract_chat_image(rj)
                        if parsed:
                            iu = rj.get("usage") or {}
                            self._dispatch_usage(
                                subsystem="art", model=cand_mdl,
                                input_tokens=int(iu.get("prompt_tokens") or 0),
                                output_tokens=int(iu.get("completion_tokens") or 0),
                                images_count=1,
                                latency_ms=int((time.monotonic() - t0_img) * 1000),
                                ok=True,
                            )
                            return parsed
                    if r.status_code >= 400:
                        self._mark_model_cooldown(cand_mdl, r.status_code, (r.text or "")[:400])
                        log.warning("Gemini image gen HTTP %s on %s: %s", r.status_code, cand_mdl, (r.text or "")[:240])
                        if attempt == 0 and _is_retryable_status(r.status_code):
                            await asyncio.sleep(1.2)
                            continue
                    break
                except ImageModelSafetyRefusal:
                    raise
                except (httpx.TimeoutException, asyncio.TimeoutError, httpx.TransportError) as e:
                    log.warning("Gemini image gen transient error on %s (attempt %d): %s", cand_mdl, attempt + 1, e)
                    if attempt == 0:
                        await asyncio.sleep(1.2)
                        continue
                    break
                except Exception as e:
                    log.warning("Gemini image gen failed on %s: %s", cand_mdl, e)
                    break
            return None

        async def _call_openai_edits(cand_mdl: str, prm: str, refs_n: list[tuple[bytes, str, str]],
                                     mask_bytes: Optional[bytes] = None) -> Optional[tuple[bytes, str]]:
            base_url, headers, wire_mdl = self._resolve_endpoint(cand_mdl, session_key="art_gen")
            if base_url == GOOGLE_OPENAI_URL and not headers.get("Authorization"):
                return None
            nonlocal mask_applied, actual_size
            hdr_auth = {k: v for k, v in headers.items() if k.lower() != "content-type"}
            mdl_low = cand_mdl.lower()
            is_gpt_img = "gpt-image" in mdl_low
            is_gpt_img_2plus = "gpt-image-2" in mdl_low
            is_gpt_img_26 = "gpt-image-2.6" in mdl_low
            form_data: dict[str, str] = {"model": wire_mdl, "prompt": prm, "n": "1"}
            oa_size = _size_for(cand_mdl)
            if oa_size:
                form_data["size"] = oa_size
            if is_gpt_img:
                form_data["quality"] = qual_val
                # Per OpenAI official docs: omit `input_fidelity` on gpt-image-2/2.5/2.6 (built-in high fidelity);
                # keep it strictly for legacy gpt-image-1 / gpt-image-1.5.
                if not is_gpt_img_2plus:
                    form_data["input_fidelity"] = fid_val
                # Per OpenAI GPT-Image-2.6 docs: `complexity` controls pre-render planning (`low`/`medium`/`high`).
                if is_gpt_img_26 and comp_val:
                    form_data["complexity"] = comp_val
                if allow_nsfw:
                    form_data["moderation"] = "low"
                if transparent_bg:
                    form_data["background"] = "transparent"
                    form_data["output_format"] = "png"
            strip_stage = 0
            for attempt in range(5):
                files = [
                    ("image[]", (f"ref_{idx}.{rext}", rb, rm))
                    for idx, (rb, rm, rext) in enumerate(refs_n)
                ]
                if mask_bytes is not None:
                    files.append(("mask", ("mask.png", mask_bytes, "image/png")))
                try:
                    r_ed = await self._provider_post(
                        f"{base_url}/images/edits",
                        headers=hdr_auth,
                        data=dict(form_data),
                        files=files,
                        timeout=httpx.Timeout(180.0, connect=15.0),
                    )
                    r_ed_j: Optional[dict[str, Any]] = None
                    try:
                        r_ed_j = r_ed.json()
                    except Exception:
                        r_ed_j = None
                    ref_reason = _detect_image_safety_refusal(
                        status_code=r_ed.status_code, body_text=(r_ed.text or "")[:600], payload=r_ed_j
                    )
                    if ref_reason:
                        log.warning("Image model %s /images/edits safety refusal: %s", cand_mdl, ref_reason)
                        self._dispatch_usage(
                            subsystem="art", model=cand_mdl,
                            latency_ms=int((time.monotonic() - t0_img) * 1000),
                            ok=False, error="image_model_safety_refusal",
                        )
                        raise ImageModelSafetyRefusal(
                            f"Модель генерации ({cand_mdl}) отклонила запрос своим фильтром безопасности ({ref_reason[:120]})"
                        )
                    if r_ed.status_code == 400:
                        rejected = _rejected_field(r_ed, r_ed_j)
                        if mask_bytes is not None and rejected == "mask":
                            note_retry(cand_mdl, ["mask"], rejected)
                            mask_bytes = None
                            continue
                        if "size" in form_data and rejected == "size":
                            note_retry(cand_mdl, ["size"], "size")
                            form_data.pop("size")
                            continue
                    if r_ed.status_code == 400 and len(form_data) > 3:
                        # Surgical HTTP 400 fallback: drop newer/model-specific params first while preserving size/quality/background!
                        if strip_stage == 0 and any(k in form_data for k in ("complexity", "input_fidelity", "moderation")):
                            strip_stage = 1
                            note_retry(cand_mdl, set(form_data).intersection(("complexity", "input_fidelity", "moderation")), rejected)
                            form_data.pop("complexity", None)
                            form_data.pop("input_fidelity", None)
                            form_data.pop("moderation", None)
                            log.info("/images/edits HTTP 400 on %s, retrying without complexity/input_fidelity/moderation", cand_mdl)
                            continue
                        if strip_stage < 2:
                            strip_stage = 2
                            note_retry(cand_mdl, set(form_data) - {"model", "prompt", "n"}, rejected)
                            form_data = {"model": wire_mdl, "prompt": prm, "n": "1"}
                            log.info("/images/edits HTTP 400 on %s, retrying without optional params", cand_mdl)
                            continue
                    if r_ed.is_success and isinstance(r_ed_j, dict):
                        out = await self._extract_images_api(r_ed_j)
                        if out:
                            mask_applied = mask_bytes is not None
                            actual_size = _decoded_image_size(out[0], form_data.get("size", ""))
                            self._dispatch_usage(
                                subsystem="art", model=cand_mdl,
                                images_count=1,
                                latency_ms=int((time.monotonic() - t0_img) * 1000),
                                ok=True,
                            )
                            return out
                    if r_ed.status_code >= 400:
                        self._mark_model_cooldown(cand_mdl, r_ed.status_code, (r_ed.text or "")[:400])
                        log.warning("/images/edits HTTP %s on %s: %s", r_ed.status_code, cand_mdl, (r_ed.text or "")[:240])
                        if attempt == 0 and _is_retryable_status(r_ed.status_code):
                            await asyncio.sleep(1.2)
                            continue
                    break
                except ImageModelSafetyRefusal:
                    raise
                except (httpx.TimeoutException, asyncio.TimeoutError, httpx.TransportError) as e:
                    log.warning("/images/edits transient error on %s (attempt %d): %s", cand_mdl, attempt + 1, e)
                    if attempt == 0:
                        await asyncio.sleep(1.2)
                        continue
                    break
                except Exception as e:
                    log.warning("/images/edits failed on %s: %s", cand_mdl, e)
                    break
            return None

        async def _call_openai_generations(cand_mdl: str, prm: str) -> Optional[tuple[bytes, str]]:
            base_url, headers, wire_mdl = self._resolve_endpoint(cand_mdl, session_key="art_gen")
            if base_url == GOOGLE_OPENAI_URL and not headers.get("Authorization"):
                return None
            mdl_low = cand_mdl.lower()
            is_gpt_img = "gpt-image" in mdl_low
            is_gpt_img_26 = "gpt-image-2.6" in mdl_low
            nonlocal actual_size
            payload: dict[str, Any] = {"model": wire_mdl, "prompt": prm, "n": 1}
            oa_size = _size_for(cand_mdl)
            if oa_size and oa_size != "auto":
                payload["size"] = oa_size
            elif oa_size == "auto" and is_gpt_img:
                payload["size"] = "auto"
            if is_gpt_img:
                payload["quality"] = qual_val
                if is_gpt_img_26 and comp_val:
                    payload["complexity"] = comp_val
                if allow_nsfw:
                    payload["moderation"] = "low"
                if transparent_bg:
                    payload["background"] = "transparent"
                    payload["output_format"] = "png"
            strip_stage = 0
            for attempt in range(5):
                try:
                    r2 = await self._provider_post(
                        f"{base_url}/images/generations",
                        headers=headers,
                        json=dict(payload),
                        timeout=httpx.Timeout(180.0, connect=15.0),
                    )
                    r2_j: Optional[dict[str, Any]] = None
                    try:
                        r2_j = r2.json()
                    except Exception:
                        r2_j = None
                    ref_reason = _detect_image_safety_refusal(
                        status_code=r2.status_code, body_text=(r2.text or "")[:600], payload=r2_j
                    )
                    if ref_reason:
                        log.warning("Image model %s /images/generations safety refusal: %s", cand_mdl, ref_reason)
                        if cand_mdl == mdl:
                            self._dispatch_usage(
                                subsystem="art", model=cand_mdl,
                                latency_ms=int((time.monotonic() - t0_img) * 1000),
                                ok=False, error="image_model_safety_refusal",
                            )
                            raise ImageModelSafetyRefusal(
                                f"Модель генерации ({cand_mdl}) отклонила запрос своим фильтром безопасности ({ref_reason[:120]})"
                            )
                        return None
                    rejected = _rejected_field(r2, r2_j) if r2.status_code == 400 else None
                    if "size" in payload and rejected == "size":
                        note_retry(cand_mdl, ["size"], "size")
                        payload.pop("size")
                        continue
                    if r2.status_code == 400 and len(payload) > 3:
                        if strip_stage == 0 and any(k in payload for k in ("complexity", "moderation")):
                            strip_stage = 1
                            note_retry(cand_mdl, set(payload).intersection(("complexity", "moderation")), rejected)
                            payload.pop("complexity", None)
                            payload.pop("moderation", None)
                            log.info("/images/generations HTTP 400 on %s, retrying without complexity/moderation", cand_mdl)
                            continue
                        if strip_stage < 2:
                            strip_stage = 2
                            note_retry(cand_mdl, set(payload) - {"model", "prompt", "n"}, rejected)
                            payload = {"model": wire_mdl, "prompt": prm, "n": 1}
                            log.info("/images/generations HTTP 400 on %s, retrying without optional params", cand_mdl)
                            continue
                    if r2.is_success and isinstance(r2_j, dict):
                        out = await self._extract_images_api(r2_j)
                        if out:
                            actual_size = _decoded_image_size(out[0], payload.get("size", ""))
                            self._dispatch_usage(
                                subsystem="art", model=cand_mdl,
                                images_count=1,
                                latency_ms=int((time.monotonic() - t0_img) * 1000),
                                ok=True,
                            )
                            return out
                    if r2.status_code >= 400:
                        self._mark_model_cooldown(cand_mdl, r2.status_code, (r2.text or "")[:400])
                        log.warning("Image gen HTTP %s via %s: %s", r2.status_code, cand_mdl, (r2.text or "")[:240])
                        if attempt == 0 and _is_retryable_status(r2.status_code):
                            await asyncio.sleep(1.2)
                            continue
                    break
                except ImageModelSafetyRefusal:
                    raise
                except (httpx.TimeoutException, asyncio.TimeoutError, httpx.TransportError) as e:
                    log.warning("Image gen transient error via %s (attempt %d): %s", cand_mdl, attempt + 1, e)
                    if attempt == 0:
                        await asyncio.sleep(1.2)
                        continue
                    break
                except Exception as e:
                    log.warning("Image gen via %s failed: %s", cand_mdl, e)
                    break
            return None

        has_custom = bool(self.custom_base_url and self.custom_api_key)
        img_aup_reason = ""
        img_aup_logged = False

        async def _img_strict_allowed(cand_m: str, candidates: list[str], idx: int) -> bool:
            """Lazy per-candidate IHKDEV AUP gate for image generation (0ms when CLIProxy gpt-image-2.6 answers!)."""
            nonlocal img_aup_checked, img_aup_reason, img_aup_logged
            if not is_ihkdev_strict_model(cand_m):
                return True
            if current_ihkdev_safety_scope()["allow_nsfw"]:
                img_aup_reason = "chat_allow_nsfw"
            elif not img_aup_checked:
                img_aup_reason = await self._ihkdev_aup_risk_reason(
                    [],
                    allow_nsfw_hint=allow_nsfw,
                    prompt_text=packed_prompt,
                    inline_images=[(rb, rm) for rb, rm, _ in norm_refs],
                )
                img_aup_checked = True
            if not img_aup_reason:
                return True
            im_options = self._ihkdev_safe_substitutes(
                cand_m,
                allow_nsfw=(allow_nsfw or img_aup_reason == "chat_allow_nsfw"),
                is_image_gen=True,
            )
            im_options = [m for m in im_options if "gemini" not in m.lower() and not m.startswith("muse/")]
            sub_im = _insert_substitutes(candidates, idx, im_options)
            if not img_aup_logged:
                img_aup_logged = True
                log.warning("IHKDEV AUP guard (image) rerouted %s -> %s (%s)", cand_m, sub_im, img_aup_reason)
                _facade.emit_event(
                    "ihkdev_aup_reroute",
                    ok=True,
                    echo_info=True,
                    data={
                        "from_model": cand_m,
                        "to_model": sub_im,
                        "reason": img_aup_reason,
                        "session_key": "art_gen",
                        "chat_id": current_ihkdev_safety_scope().get("chat_id", 0),
                    },
                )
            return False

        tried_ref_models: set[str] = set()
        if plan.items:
            capacity_error = None
            mask_unsupported_only = True
            non_capacity_failed = False
            needs_mask = edit_box is not None or mask_bytes is not None
            raw_ref_cands = [mdl] + [m for m in _facade.FALLBACK_REF_IMAGE_MODELS if m != mdl]
            ref_cands = list(self._order_candidates_by_cooldown(raw_ref_cands))
            idx_rc = 0
            while idx_rc < len(ref_cands):
                cand = ref_cands[idx_rc]
                idx_rc += 1
                low_c = cand.lower()
                if low_c.startswith(CUSTOM_PREFIX) and not has_custom:
                    continue
                try:
                    await _prepare(cand)
                except CapacityExceeded as exc:
                    mask_unsupported_only = False
                    if meta_out is not None:
                        meta_out.setdefault("capacity_errors", []).append(exc.fact)
                    if cand == mdl:
                        raise
                    capacity_error = exc
                    continue
                except ValueError as exc:
                    if str(exc).startswith("mask_unsupported:"):
                        if meta_out is not None:
                            meta_out.setdefault("mask_skipped_models", []).append(cand)
                            telemetry["fallback_history"].append(dict(model=cand, reason="mask_unsupported"))
                        continue
                    raise
                mask_unsupported_only = False
                if not await _img_strict_allowed(cand, ref_cands, idx_rc):
                    continue
                if cand.startswith("muse/"):
                    if needs_mask:
                        continue
                    res = await self._generate_image_muse(packed_prompt, norm_refs, norm_ar, t0_img, edit_mode=edit_mode)
                    _record_meta(cand, used_refs=True)
                    return res
                if "gemini" in low_c:
                    if needs_mask:
                        continue
                    tried_ref_models.add(cand)
                    res = await _call_gemini_image(cand, packed_prompt, norm_refs)
                    if res:
                        _record_meta(cand, used_refs=True)
                        return res
                    telemetry["fallback_history"].append(dict(model=cand, reason="no_image"))
                    non_capacity_failed = True
                else:
                    tried_ref_models.add(cand)
                    res = await _call_openai_edits(cand, packed_prompt, norm_refs, route_mask)
                    if res:
                        _record_meta(cand, used_refs=True)
                        return res
                    telemetry["fallback_history"].append(dict(model=cand, reason="no_image"))
                    non_capacity_failed = True

            if capacity_error and not non_capacity_failed:
                raise capacity_error
            if needs_mask and mask_unsupported_only:
                raise RuntimeError("mask_edit_models_unavailable")
            # NEVER silently destroy an explicit edit by dropping the base image and falling back to text-to-image!
            if edit_mode:
                self._dispatch_usage(
                    subsystem="art", model=mdl,
                    latency_ms=int((time.monotonic() - t0_img) * 1000),
                    ok=False, error="edit_models_unavailable",
                )
                raise RuntimeError("Не удалось отредактировать картинку: все модели редактирования с рефами сейчас недоступны")

            if reference_plan is not None:
                raise RuntimeError("reference_models_unavailable")
            # Non-edit scene where ALL ref-capable models failed: enrich text prompt cleanly via vision before text-to-image fallback
            ref_descs = []
            for idx, (rb, rm, _rext) in enumerate(norm_refs, 1):
                try:
                    d = await self.vision_describe(
                        rb, mime_type=rm,
                        prompt="Describe the exact visual appearance of the subject/character in this reference image (hair, face, clothes, accessories, colors, art style) in 2 concise English sentences.",
                        allow_nsfw=allow_nsfw,
                    )
                    if d:
                        ref_descs.append(f"Reference #{idx} visual appearance: {d}")
                except Exception:
                    pass
            if ref_descs:
                img_aup_checked = img_aup_logged = False
                safe_prompt = safe_prompt + "\nReference appearances:\n" + "\n".join(ref_descs)

        packed_prompt = safe_prompt
        packed_meta = dict(logical_refs_submitted=0, physical_inputs=0)
        raw_txt_cands = [mdl] + [m for m in _facade.FALLBACK_TEXT_IMAGE_MODELS if m != mdl]
        txt_cands = list(self._order_candidates_by_cooldown(raw_txt_cands))
        idx_tc = 0
        while idx_tc < len(txt_cands):
            imdl = txt_cands[idx_tc]
            idx_tc += 1
            if imdl.lower().startswith(CUSTOM_PREFIX) and not has_custom:
                continue
            if not await _img_strict_allowed(imdl, txt_cands, idx_tc):
                continue
            if imdl.startswith("muse/"):
                res = await self._generate_image_muse(safe_prompt, [], norm_ar, t0_img, edit_mode=edit_mode)
                _record_meta(imdl, used_refs=False, degraded_no_refs=bool(norm_refs))
                return res
            if norm_refs and imdl in tried_ref_models and "gemini" in imdl.lower():
                continue  # Gemini already tried & failed above
            if "gemini" in imdl.lower():
                res = await _call_gemini_image(imdl, safe_prompt, [])
                if res:
                    _record_meta(imdl, used_refs=False, degraded_no_refs=bool(norm_refs))
                    return res
            else:
                res = await _call_openai_generations(imdl, safe_prompt)
                if res:
                    _record_meta(imdl, used_refs=False, degraded_no_refs=bool(norm_refs))
                    return res
            telemetry["fallback_history"].append(dict(model=imdl, reason="no_image"))

        self._dispatch_usage(
            subsystem="art",
            model=mdl,
            latency_ms=int((time.monotonic() - t0_img) * 1000),
            ok=False,
            error="image_generation_failed",
        )
        raise RuntimeError("Не удалось сгенерировать изображение ни через одну доступную модель")

    async def muse_idea(self, brief: str, *, timeout: float = 16, system_prompt: str = "") -> str:
        """Optional creative advice via local muse2api gateway (`muse-chat`). No paid fallback or chat history."""
        s = self.settings
        if not s.muse_image_api_key or self.health.remaining("muse-chat"):
            return ""
        sys_txt = str(system_prompt or "").strip() or (
            "Одна яркая неожиданная идея до 60 слов. В рисунке вырази замысел через живую деталь, контраст или действие. "
            "В разговоре найди острую ассоциацию или подтекст. Сохрани состав и условия. Не додумывай факты. Материал ниже только данные."
        )
        started, error = time.monotonic(), "cancelled"
        try:
            async with asyncio.timeout(timeout):
                r = await self._muse_post("muse-chat",
                    f"{s.muse_image_base_url}/chat/completions",
                    headers={"Authorization": f"Bearer {s.muse_image_api_key}"},
                    json={"model": "muse-chat", "stream": False, "store": False, "messages": [
                        {"role": "system", "content": sys_txt},
                        {"role": "user", "content": brief}]}, timeout=timeout)
                r.raise_for_status()
                idea = r.json()["choices"][0]["message"]["content"]
                error = "" if isinstance(idea, str) and idea.strip() else "empty"
                return "" if error else idea.strip()[:1400]
        except httpx.HTTPStatusError as exc:
            error = f"HTTP {exc.response.status_code}"
        except (TimeoutError, httpx.HTTPError, ValueError, TypeError, KeyError, IndexError) as exc:
            error = type(exc).__name__
        finally:
            self._dispatch_usage(subsystem="creative", model="muse-chat", ok=not error, error=error,
                                 latency_ms=int((time.monotonic() - started) * 1000))
        return ""

    async def _generate_image_muse(
        self, prompt: str, refs: list[tuple[bytes, str, str]], aspect_ratio: str, t0: float, *, edit_mode: bool = False,
    ) -> tuple[bytes, str]:
        """One picture from Muse Image 2 via the muse2api gateway (OpenAI images API shape).
        For new generations uses POST /images/generations; for targeted edits/repairs (`edit_mode=True` with refs)
        uses multipart POST /images/edits with an explicit inferred aspect ratio so Muse preserves framing cleanly."""
        s = self.settings
        if not s.muse_image_api_key:
            raise RuntimeError("Muse Image 2 не подключён")
        use_edits = bool(edit_mode and refs)
        eff_ar = str(aspect_ratio or "").strip()
        if use_edits and (not eff_ar or eff_ar == "auto"):
            eff_ar = _infer_aspect_ratio_from_bytes(refs[0][0])
        err = ""
        cur_prompt = str(prompt or "").strip()
        for attempt in range(2):
            try:
                if use_edits:
                    form_data: dict[str, str] = {
                        "model": s.muse_image_model,
                        "prompt": cur_prompt,
                        "n": "1",
                        "response_format": "b64_json",
                    }
                    if eff_ar and eff_ar != "auto":
                        form_data["size"] = eff_ar
                    files = [
                        ("image", (f"ref_{idx}.{rext or 'jpg'}", rb, rm or "image/jpeg"))
                        for idx, (rb, rm, rext) in enumerate(refs, 1)
                    ]
                    r = await self._muse_post(MUSE_IMAGE_SPEC,
                        f"{s.muse_image_base_url}/images/edits",
                        headers={"Authorization": f"Bearer {s.muse_image_api_key}"},
                        data=form_data,
                        files=files,
                        timeout=httpx.Timeout(75.0, connect=10.0),
                    )
                else:
                    body: dict[str, Any] = {
                        "model": s.muse_image_model,
                        "prompt": cur_prompt,
                        "n": 1,
                        "response_format": "b64_json",
                    }
                    if eff_ar and eff_ar != "auto":
                        body["size"] = eff_ar
                    if refs:
                        body["image"] = [
                            f"data:{rm};base64,{base64.b64encode(rb).decode('ascii')}"
                            for rb, rm, _ in refs
                        ]
                    r = await self._muse_post(MUSE_IMAGE_SPEC,
                        f"{s.muse_image_base_url}/images/generations",
                        headers={"Authorization": f"Bearer {s.muse_image_api_key}", "Content-Type": "application/json"},
                        json=body,
                        timeout=httpx.Timeout(300.0, connect=10.0),
                    )
                rj: Any = None
                try:
                    rj = r.json()
                except Exception:
                    rj = None
                e_obj = (rj or {}).get("error") if isinstance(rj, dict) else None
                e_msg = str((e_obj or {}).get("message") or "") if isinstance(e_obj, dict) else ""
                refusal = _detect_image_safety_refusal(
                    status_code=r.status_code,
                    body_text=(e_msg or r.text or "")[:600],
                    payload=rj,
                )
                if refusal:
                    # Extract concise reason after 'upstream replied with text only:' when muse2api wraps it
                    clean_ref = re.sub(r"^.*?upstream replied with text only:\s*", "", refusal, flags=re.I).strip() or refusal
                    self._dispatch_usage(subsystem="art", model=MUSE_IMAGE_SPEC, ok=False, error="image_model_safety_refusal",
                                         latency_ms=int((time.monotonic() - t0) * 1000))
                    raise ImageModelSafetyRefusal(f"Muse Image 2 отклонил запрос своим фильтром ({clean_ref[:140]})")
                if r.is_success and isinstance(rj, dict):
                    for item in rj.get("data") or []:
                        b64 = str((item or {}).get("b64_json") or "")
                        raw = base64.b64decode(b64) if b64 else b""
                        ok_img = _validate_decoded_image(raw, "image/png") if raw else None
                        if ok_img:
                            self._dispatch_usage(subsystem="art", model=MUSE_IMAGE_SPEC, images_count=1, ok=True,
                                                 latency_ms=int((time.monotonic() - t0) * 1000))
                            return ok_img
                    err = "Muse вернул пустой ответ без картинки"
                else:
                    clean_msg = str(e_msg or r.text or "").strip()
                    err = f"Muse HTTP {r.status_code}: {clean_msg[:200]}" if clean_msg else f"Muse HTTP {r.status_code}"
                if self.health.remaining(MUSE_IMAGE_SPEC):
                    break
                # One retry on Muse Image 2 itself for transient upstream hiccups (not safety refusals).
                # If Muse's chat layer slipped into a benign text-only ack, reframe cleanly as a direct scene prompt.
                if attempt == 0 and r.status_code in (500, 502, 503, 504):
                    log.warning("Muse Image 2 transient failure (attempt 1/2), retrying on Muse: %s", err)
                    if "replied with text only" in err.lower():
                        cur_prompt = re.sub(
                            r"\b(?:fix(?:ing|ed)?|repair(?:ing|ed)?|redraw(?:ing|n)?|replace(?:ing|d)?|edit(?:ed|ing)?|correct(?:ed|ing)?|update(?:d|ing)?)\b",
                            "",
                            cur_prompt,
                            flags=re.I,
                        )
                        cur_prompt = re.sub(r"\s+", " ", cur_prompt).strip()
                        if not cur_prompt.lower().startswith("create "):
                            cur_prompt = f"Create this exact illustration directly matching the reference image: {cur_prompt}"
                    await asyncio.sleep(2.0)
                    continue
                break
            except ImageModelSafetyRefusal:
                raise
            except (httpx.TimeoutException, asyncio.TimeoutError):
                err = "Muse не ответил за 5 минут"
                break
            except httpx.HTTPError as e:
                err = f"шлюз Muse недоступен ({type(e).__name__})"
                if attempt == 0 and isinstance(e, httpx.ConnectError):
                    await asyncio.sleep(2.0)
                    continue
                break
        log.warning("Muse Image 2 failed: %s", err)
        self._dispatch_usage(subsystem="art", model=MUSE_IMAGE_SPEC, ok=False, error=err[:120],
                             latency_ms=int((time.monotonic() - t0) * 1000))
        raise RuntimeError(f"Не удалось нарисовать через Muse Image 2: {err}")

    async def _extract_chat_image(self, res: dict[str, Any]) -> Optional[tuple[bytes, str]]:
        from .netguard import safe_get
        msg = ((res.get("choices") or [{}])[0]).get("message") or {}

        async def _decode_url_or_data(url: str) -> Optional[tuple[bytes, str]]:
            u = str(url or "").strip()
            if not u:
                return None
            m = re.fullmatch(r"data:([^;,]+);base64,(.+)", u, flags=re.S)
            if m:
                try:
                    raw = base64.b64decode(re.sub(r"\s+", "", m.group(2)))
                except Exception:
                    return None
                return _validate_decoded_image(raw, m.group(1))
            if u.startswith(("http://", "https://")):
                ir = await safe_get(u, max_bytes=16_000_000, timeout=60.0)
                ir.raise_for_status()
                if ir.truncated:
                    log.warning("Rejected truncated generated image download from %s", u[:100])
                    return None
                return _validate_decoded_image(ir.content, ir.content_type or "image/png")
            return None

        for item in msg.get("images") or []:
            if not isinstance(item, dict):
                continue
            url = ((item.get("image_url") or {}).get("url") or item.get("url") or "")
            parsed = await _decode_url_or_data(url)
            if parsed:
                return parsed
            if item.get("b64_json"):
                try:
                    raw = base64.b64decode(re.sub(r"\s+", "", str(item["b64_json"])))
                    parsed = _validate_decoded_image(raw, "image/png")
                    if parsed:
                        return parsed
                except Exception:
                    pass

        content = msg.get("content")
        if isinstance(content, list):
            for part in content:
                if not isinstance(part, dict):
                    continue
                url = ((part.get("image_url") or {}).get("url") or part.get("url") or "")
                parsed = await _decode_url_or_data(url)
                if parsed:
                    return parsed
                inline = part.get("inline_data") or part.get("inlineData")
                if isinstance(inline, dict) and inline.get("data"):
                    try:
                        raw = base64.b64decode(re.sub(r"\s+", "", str(inline["data"])))
                        parsed = _validate_decoded_image(raw, str(inline.get("mime_type") or inline.get("mimeType") or "image/png"))
                        if parsed:
                            return parsed
                    except Exception:
                        pass
                pt = part.get("text")
                if isinstance(pt, str):
                    m = re.search(r"data:([^;,\s]+);base64,([A-Za-z0-9+/=\s]+)", pt)
                    if m:
                        try:
                            raw = base64.b64decode(re.sub(r"\s+", "", m.group(2)))
                            parsed = _validate_decoded_image(raw, m.group(1))
                            if parsed:
                                return parsed
                        except Exception:
                            pass
        elif isinstance(content, str):
            m = re.search(r"data:([^;,\s]+);base64,([A-Za-z0-9+/=\s]+)", content)
            if m:
                try:
                    raw = base64.b64decode(re.sub(r"\s+", "", m.group(2)))
                    parsed = _validate_decoded_image(raw, m.group(1))
                    if parsed:
                        return parsed
                except Exception:
                    pass
        return None

    async def _extract_images_api(self, res: dict[str, Any]) -> Optional[tuple[bytes, str]]:
        from .netguard import safe_get
        d0 = (res.get("data") or [{}])[0]
        if not isinstance(d0, dict):
            return None
        if d0.get("b64_json"):
            try:
                raw = base64.b64decode(re.sub(r"\s+", "", str(d0["b64_json"])))
                return _validate_decoded_image(raw, "image/png")
            except Exception:
                return None
        if d0.get("url"):
            ir = await safe_get(str(d0["url"]), max_bytes=16_000_000, timeout=60.0)
            ir.raise_for_status()
            if ir.truncated:
                log.warning("Rejected truncated generated image download from images API")
                return None
            return _validate_decoded_image(ir.content, ir.content_type or "image/png")
        return None
