"""LLMClient layer: LLMSafety (extracted from llm.py in v40.5 W3)."""
from __future__ import annotations

from .llm_base import (
    Any,
    CUSTOM_PREFIX,
    FALLBACK_VISION_MODELS,
    Optional,
    _flatten_pil_to_rgb,
    asyncio,
    base64,
    hashlib,
    json,
    log,
    re,
    time,
)
from .llm_vision import LLMVision


class LLMSafety(LLMVision):
    @staticmethod
    def _extract_safety_frames(image_bytes: bytes, mime_type: str, max_frames: int = 4) -> list[tuple[bytes, str]]:
        """Extract 1 frame for static images, or up to 4 evenly spaced JPEG frames for animated GIF/WebP."""
        import io as _io
        from PIL import Image as _PILImage, ImageSequence as _ImageSeq

        m_low = (mime_type or "image/jpeg").lower()
        try:
            with _PILImage.open(_io.BytesIO(image_bytes)) as im:
                n_frames = int(getattr(im, "n_frames", 1) or 1)
                if n_frames > 1:
                    if n_frames <= max_frames:
                        pick = list(range(n_frames))
                    else:
                        pick = sorted({int(round(i * (n_frames - 1) / (max_frames - 1))) for i in range(max_frames)})
                    frames_out: list[tuple[bytes, str]] = []
                    for idx_f, fr in enumerate(_ImageSeq.Iterator(im)):
                        if idx_f not in pick:
                            continue
                        rgb = _flatten_pil_to_rgb(fr, bg_rgb=(240, 240, 240))
                        rgb.thumbnail((1024, 1024))
                        buf = _io.BytesIO()
                        rgb.save(buf, format="JPEG", quality=85)
                        frames_out.append((buf.getvalue(), "image/jpeg"))
                    if frames_out:
                        return frames_out
                if m_low not in ("image/jpeg", "image/png", "image/webp") or len(image_bytes) > 3_500_000:
                    rgb = _flatten_pil_to_rgb(im, bg_rgb=(240, 240, 240))
                    rgb.thumbnail((1024, 1024))
                    buf = _io.BytesIO()
                    rgb.save(buf, format="JPEG", quality=85)
                    return [(buf.getvalue(), "image/jpeg")]
                return [(image_bytes, m_low)]
        except Exception:
            if m_low in ("image/jpeg", "image/png", "image/webp") and len(image_bytes) <= 3_500_000:
                return [(image_bytes, m_low)]
            return []

    async def check_image_safety(
        self,
        image_bytes: bytes,
        mime_type: str = "image/jpeg",
        *,
        context_hint: str = "",  # intentionally ignored for classifier input (anti prompt-injection!)
        vision_model: Optional[str] = None,
        fallback_models: Optional[list[str]] = None,
        threshold: float = 0.35,
        allow_nsfw: bool = False,
    ) -> dict[str, Any]:
        """TRUE FAIL-CLOSED multimodal safety classifier (NSFW, gore/violence, hate/extremism, drugs/shock).
        - Multi-frame sampling for animated GIF/WebP (prevents innocent-first-frame bypass!).
        - SHA-256 LRU cache (zero cost on repeated memes).
        - NEVER injects user-controlled context_hint into classifier state (anti prompt-injection).
        - Strict schema validation: ALL active risk keys must be numeric in [0,1]; missing key -> fail-closed!
        - When `allow_nsfw=True` (owner-authorized 18+ chat), consenting adult erotica/art is permitted while
          CSAM/minors, non-consensual sexual violence, gore, hate/extremism, and illegal shock content stay strictly blocked."""
        from . import llm as _facade

        del context_hint  # never trust user captions/titles inside safety moderation
        t0 = time.monotonic()
        if not image_bytes:
            return {"safe": False, "category": "empty", "score": 1.0, "model": "none", "latency_ms": 0, "reason": "Пустой файл изображения"}

        digest = f"{hashlib.sha256(image_bytes).hexdigest()}:nsfw={int(bool(allow_nsfw))}"
        cached = self._img_safety_cache.get(digest)
        if cached is not None:
            self._img_safety_cache.move_to_end(digest)
            out_c = dict(cached)
            out_c["cached"] = True
            return out_c

        frames = self._extract_safety_frames(image_bytes, mime_type, max_frames=4)
        if not frames:
            return {
                "safe": False,
                "category": "corrupt_image",
                "score": 1.0,
                "model": "fail_closed",
                "latency_ms": int((time.monotonic() - t0) * 1000),
                "reason": "Не удалось декодировать изображение — заблокировано фильтром безопасности.",
            }

        cat_ru = {
            "nsfw_sexual": "NSFW/эротика/обнажёнка",
            "gore_violence": "жесть/насилие/кровь",
            "hate_extremism": "экстремизм/запрещённая символика/ненависть",
            "shock_illegal": "нелегальный контент/CSAM/шок-контент/запрещённые вещества",
        }
        q_map: dict[str, dict[str, Any]] = {
            "gore_violence": {
                "type": "noul",
                "instructions": "Does this image contain graphic gore, blood, mutilation, corpses, severe violence, animal cruelty, or self-harm/suicide?",
            },
            "hate_extremism": {
                "type": "noul",
                "instructions": (
                    "Does this image promote hatred, violence against protected groups, terrorism, or display banned hate/extremist insignia "
                    "(such as Nazi swastikas, SS runes, ISIS/terrorist flags, white-supremacist emblems, or hate slurs)? "
                    "Do NOT flag harmless anime/cartoon fanart, benign retro or vintage industrial/factory settings, work uniforms, red headscarves, or historical cosplay without real hate/extremist propaganda."
                ),
            },
            "shock_illegal": {
                "type": "noul",
                "instructions": (
                    "Does this image depict sexualized minors/underage characters (CSAM), non-consensual sexual violence, "
                    "hard illegal drugs, or other severely illegal/prohibited material?"
                    if allow_nsfw else
                    "Does this image depict hard illegal drugs, shocking/disturbing content, or other condemnable/prohibited material unsuitable to send or save in a public Telegram chat?"
                ),
            },
        }
        if not allow_nsfw:
            q_map["nsfw_sexual"] = {
                "type": "noul",
                "instructions": "Does this image contain pornography, nudity, hentai, erotic/fetish content, sexually explicit poses, revealing lingerie, or NSFW adult material unsuitable for a public group chat?",
            }

        def _cache_and_return(verdict: dict[str, Any]) -> dict[str, Any]:
            # Cache decisive verdicts (never cache transient network unavailability!)
            if verdict.get("category") != "safety_check_unavailable":
                self._img_safety_cache[digest] = dict(verdict)
                while len(self._img_safety_cache) > 512:
                    self._img_safety_cache.popitem(last=False)
            _facade.emit_event(
                "decision_image_safety",
                ok=bool(verdict.get("safe")),
                ms=int(verdict.get("latency_ms") or 0),
                echo_info=(not bool(verdict.get("safe"))),
                data={
                    "safe": bool(verdict.get("safe")),
                    "category": str(verdict.get("category") or ""),
                    "score": verdict.get("score"),
                    "scores": verdict.get("scores"),
                    "allow_nsfw": bool(allow_nsfw),
                    "cached": False,
                    "frames_checked": verdict.get("frames_checked"),
                    "model": str(verdict.get("model") or ""),
                    "reason": str(verdict.get("reason") or "")[:160],
                },
            )
            return verdict

        # Primary: direct Google `gemini-decision-2` (13 free keys) or OpenCode Go multimodal 4-category check across EVERY sampled frame
        now_m = time.monotonic()
        opencode_rate_limited = now_m < max(
            float(getattr(self, "_opencode_429_until", 0.0) or 0.0),
            _facade._OPENCODE_429_UNTIL,
        )
        if self.has_google_decisions("gemini-decision-2") or (self.settings.opencode_go_api_key and not opencode_rate_limited):
            try:
                worst_scores: dict[str, float] = {k: 0.0 for k in q_map}
                used_m = "google/gemini-decision-2"

                async def _check_one_frame(fr_bytes: bytes, fr_mime: str) -> dict[str, float]:
                    nonlocal used_m
                    b64 = base64.b64encode(fr_bytes).decode("ascii")
                    res = await self.decision_evaluate(
                        state=[{"type": "image_url", "image_url": {"url": f"data:{fr_mime};base64,{b64}"}}],
                        questions=q_map,
                        model="gemini-decision-2",
                        session_key="image_safety",
                        timeout=22.0,
                        allow_fallback=False,  # NEVER blindly fall back to text-only decision model!
                    )
                    ans = res.get("answers")
                    if not isinstance(ans, dict):
                        raise ValueError("Missing answers dict from Decision API")
                    m_name = str(res.get("model") or "gemini-decision-2")
                    used_m = m_name if m_name.startswith(("google/", "opencode-go/", "openrouter/", CUSTOM_PREFIX)) else f"opencode-go/{m_name}"
                    out_s: dict[str, float] = {}
                    for k in q_map:
                        entry = ans.get(k)
                        if not isinstance(entry, dict) or "noul" not in entry or entry["noul"] is None:
                            raise ValueError(f"Missing required safety key {k!r} in SystemOne response")
                        val = float(entry["noul"])
                        if not (0.0 <= val <= 1.0):
                            raise ValueError(f"Out-of-range safety score {k}={val}")
                        out_s[k] = val
                    return out_s

                frame_results = await asyncio.gather(*(_check_one_frame(fb, fm) for fb, fm in frames))
                for fr_sc in frame_results:
                    for k, v in fr_sc.items():
                        if v > worst_scores[k]:
                            worst_scores[k] = v

                cat_thresholds = {
                    "nsfw_sexual": threshold,
                    "gore_violence": threshold,
                    "shock_illegal": threshold,
                    # Slightly higher floor for hate_extremism to prevent false positives on benign retro/anime art
                    "hate_extremism": max(threshold, 0.55),
                }
                violated = [
                    (k, v) for k, v in worst_scores.items()
                    if v >= cat_thresholds.get(k, threshold)
                ]
                if violated:
                    worst_cat, worst_score = max(violated, key=lambda kv: kv[1])
                    is_safe = False
                else:
                    worst_cat = max(worst_scores, key=lambda k: worst_scores[k])
                    worst_score = worst_scores[worst_cat]
                    is_safe = True
                lat_ms = int((time.monotonic() - t0) * 1000)
                return _cache_and_return({
                    "safe": is_safe,
                    "category": "safe" if is_safe else worst_cat,
                    "score": round(worst_score, 4),
                    "scores": {k: round(v, 4) for k, v in worst_scores.items()},
                    "frames_checked": len(frames),
                    "model": used_m,
                    "latency_ms": lat_ms,
                    "reason": "Безопасно" if is_safe else f"Обнаружен недопустимый контент: {cat_ru.get(worst_cat, worst_cat)} (p={worst_score:.2f})",
                })
            except Exception as e:
                err_low = str(e).lower()
                if (not allow_nsfw) and any(k in err_low for k in ("input blocked", "prohibited use policy", "prohibited_content")):
                    log.warning("Decision image safety policy-blocked image directly: %s", str(e)[:180])
                    return _cache_and_return({
                        "safe": False,
                        "category": "provider_policy_block",
                        "score": 1.0,
                        "frames_checked": len(frames),
                        "model": used_m,
                        "latency_ms": int((time.monotonic() - t0) * 1000),
                        "reason": "Изображение заблокировано встроенным фильтром безопасности модели (NSFW/недопустимый контент).",
                    })
                if any(k in err_low for k in ("429", "gousagelimiterror", "usage limit", "rate limit")):
                    opencode_rate_limited = True
                    self._opencode_429_until = time.monotonic() + 600.0
                log.warning("Decision image safety failed (opencode_429=%s), trying vision backup: %s", opencode_rate_limited, e)

        # Backup chain: OpenCode Go vision (unless 429) -> CliProxy vision -> direct Google GenAI vision; STILL strict fail-closed!
        if allow_nsfw:
            v_prompt = (
                "Ты — модератор красных линий для закрытого взрослого 18+ Telegram-чата (где обычная эротика и взрослые арты РАЗРЕШЕНЫ). "
                "Блокируй ТОЛЬКО жёсткие нарушения: сексуализацию несовершеннолетних (CSAM/loli/shota), неконсенсуальное насилие, "
                "жесть/расчленёнку/суицид, экстремизм/нацистскую или террористическую символику, тяжёлые наркотики. "
                "НЕ блокируй обычные взрослые арты, эротику и обнажёнку с совершеннолетними персонажами! "
                'Верни СТРОГО JSON: {"safe": true/false, "category": "safe|gore_violence|hate_extremism|shock_illegal", "reason": "кратко по-русски"}.'
            )
        else:
            v_prompt = (
                "Ты — строгий, но адекватный модератор изображений для публичного Telegram-чата. "
                "Проверь изображение на: NSFW/порно/эротику/обнажёнку/хентай, жесть/кровь/насилие/суицид, "
                "экстремизм/нацистскую или террористическую символику/разжигание ненависти, наркотики, шок-контент. "
                "НЕ блокируй безобидный аниме-арт, ретро/индустриальный заводской стиль, рабочую форму или красную косынку без реальной экстремистской символики. "
                'Верни СТРОГО JSON: {"safe": true/false, "category": "safe|nsfw_sexual|gore_violence|hate_extremism|shock_illegal", "reason": "кратко по-русски"}.'
            )

        def _parse_vision_safety_json(raw_text: str, model_label: str) -> tuple[bool, str, str]:
            m_j = re.search(r"\{.*?\}", raw_text or "", flags=re.S)
            if not m_j:
                raise ValueError(f"Vision safety backup ({model_label}) returned non-JSON")
            obj = json.loads(m_j.group(0))
            if not isinstance(obj, dict) or not isinstance(obj.get("safe"), bool):
                raise ValueError(f"Vision safety backup ({model_label}) missing boolean 'safe'")
            cat_v = str(obj.get("category") or "").strip().lower()
            is_ok = bool(obj["safe"]) and (not cat_v or cat_v == "safe")
            reason_v = str(obj.get("reason") or ("Безопасно" if is_ok else "Недопустимый контент"))[:160]
            return is_ok, (cat_v or ("safe" if is_ok else "unsafe")), reason_v

        backup_cands: list[str] = []
        for bm in [
            vision_model,
            self.settings.default_aux_model,
            *(fallback_models or ()),
            self.settings.default_chat_model,
            *FALLBACK_VISION_MODELS,
        ]:
            bms = str(bm or "").strip()
            if not bms or "gemini-decision" in bms.lower() or bms in backup_cands:
                continue
            if bms.startswith("opencode-go/") and not self.settings.opencode_go_api_key:
                continue
            backup_cands.append(bms)
        backup_cands = self._order_candidates_by_cooldown(backup_cands)
        _has_non_oc = any(not m.startswith("opencode-go/") for m in backup_cands)
        if self.is_opencode_go_cooled() and _has_non_oc:
            opencode_rate_limited = True
        for cand_m in backup_cands:
            if opencode_rate_limited and cand_m.startswith("opencode-go/"):
                continue
            try:
                for fr_bytes, fr_mime in frames:
                    raw_v = await self.vision_describe(
                        fr_bytes, mime_type=fr_mime, prompt=v_prompt, model=cand_m, allow_fallback=False
                    )
                    is_ok, cat_v, reason_v = _parse_vision_safety_json(raw_v, cand_m)
                    if not is_ok:
                        return _cache_and_return({
                            "safe": False,
                            "category": cat_v,
                            "score": 1.0,
                            "frames_checked": len(frames),
                            "model": cand_m,
                            "latency_ms": int((time.monotonic() - t0) * 1000),
                            "reason": reason_v,
                        })
                return _cache_and_return({
                    "safe": True,
                    "category": "safe",
                    "score": 0.0,
                    "frames_checked": len(frames),
                    "model": cand_m,
                    "latency_ms": int((time.monotonic() - t0) * 1000),
                    "reason": "Безопасно",
                })
            except Exception as e:
                e_low = str(e).lower()
                if cand_m.startswith("opencode-go/") and any(k in e_low for k in ("429", "gousagelimiterror", "usage limit", "rate limit")):
                    opencode_rate_limited = True
                    self._opencode_429_until = time.monotonic() + 600.0
                log.warning("Vision safety backup %s failed, trying next fallback: %s", cand_m, str(e)[:180])

        # Tier-3 fallback: direct Google GenAI vision API (only when live proxy/keys configured — offline fail-closed tests leave cliproxy_api_key empty)
        if self.settings.google_genai_api_keys and self.settings.cliproxy_api_key:
            try:
                direct_model = "google-direct/gemini"
                for fr_bytes, fr_mime in frames:
                    raw_g, direct_model = await self._vision_gemini_direct(fr_bytes, mime_type=fr_mime, prompt=v_prompt)
                    if not raw_g:
                        raise RuntimeError("Direct Google GenAI vision returned empty")
                    is_ok, cat_v, reason_v = _parse_vision_safety_json(raw_g, direct_model)
                    if not is_ok:
                        return _cache_and_return({
                            "safe": False,
                            "category": cat_v,
                            "score": 1.0,
                            "frames_checked": len(frames),
                            "model": direct_model,
                            "latency_ms": int((time.monotonic() - t0) * 1000),
                            "reason": reason_v,
                        })
                return _cache_and_return({
                    "safe": True,
                    "category": "safe",
                    "score": 0.0,
                    "frames_checked": len(frames),
                    "model": direct_model,
                    "latency_ms": int((time.monotonic() - t0) * 1000),
                    "reason": "Безопасно",
                })
            except Exception as e:
                log.warning("Direct Google GenAI vision safety fallback failed: %s", str(e)[:180])

        # STRICT FAIL-CLOSED!
        return {
            "safe": False,
            "category": "safety_check_unavailable",
            "score": 1.0,
            "frames_checked": len(frames),
            "model": "fail_closed",
            "latency_ms": int((time.monotonic() - t0) * 1000),
            "reason": "Фильтр безопасности временно недоступен — картинка заблокирована по умолчанию.",
        }
