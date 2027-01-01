"""LLMClient layer: LLMChat (extracted from llm.py in v40.5 W3)."""
from __future__ import annotations

from .harness import toolset_metrics
from .llm_base import (
    Any,
    CHAT_FALLBACK_BUDGET_SEC,
    CUSTOM_PREFIX,
    DecisionProviderCooldownError,
    DecisionSafetyRefusalError,
    DialogueUnavailable,
    FALLBACK_CHAT_MODELS,
    FLASH,
    GOOGLE_OPENAI_URL,
    HELIUM_CHAIN,
    MUSE_IMAGE_SPEC,
    MultimodalTurn,
    ObservationStore,
    Optional,
    Sequence,
    TERRA,
    _IHKDEV_BORDERLINE_RE,
    _IHKDEV_HARD_MINOR_RE,
    _IHKDEV_HARD_NSFW_RE,
    _build_ihkdev_coverage_windows,
    _cliproxy_session_id,
    _extract_ihkdev_scan_payload_split,
    _extract_reasoning_text,
    _filter_initial_images,
    _has_inline_images,
    _insert_substitutes,
    _model_supports_inline_images,
    _payload_has_images,
    _responses_choice,
    _responses_payload,
    _retry_image_400,
    _strip_payload_images,
    asyncio,
    base64,
    current_ihkdev_safety_scope,
    dialogue_messages,
    extract_cached_tokens_opt,
    extract_reasoning_tokens,
    flatten_image_for_vision,
    hashlib,
    httpx,
    infer_subsystem_from_session,
    is_ihkdev_strict_model,
    is_policy_refusal,
    json,
    log,
    normalize_tool_calls,
    re,
    salvage_inline_tool_calls,
    strip_inline_images,
    time,
)
from .llm_decisions import LLMDecisions


class LLMChat(LLMDecisions):
    async def _ihkdev_aup_risk_reason(
        self,
        messages: Sequence[dict[str, Any]],
        *,
        allow_nsfw_hint: bool = False,
        prompt_text: str = "",
        inline_images: Optional[list[tuple[bytes, str]]] = None,
    ) -> str:
        """Zero-leak AUP pre-flight guard for IHKDEV strict families (`custom/(claude|gemini|gpt)`).

        Returns empty string if safe to send to IHKDEV strict family, else a non-empty reason string
        causing transparent reroute to a permissive IHKDEV or non-IHKDEV model.
        """
        scope = current_ihkdev_safety_scope()
        if allow_nsfw_hint or bool(scope.get("allow_nsfw", False)):
            return "chat_allow_nsfw"
        hard_scan_text, untrusted_text, media_blocks = _extract_ihkdev_scan_payload_split(
            messages, prompt_text=prompt_text, inline_images=inline_images
        )
        for block in media_blocks:
            if block["type"] == "unverified":
                return block["kind"] + "_unverified"
        if hard_scan_text:
            if _IHKDEV_HARD_MINOR_RE.search(hard_scan_text):
                return "hard_minor_risk"
            if _IHKDEV_HARD_NSFW_RE.search(hard_scan_text):
                return "hard_nsfw_text"
        borderline_m = _IHKDEV_BORDERLINE_RE.search(untrusted_text) if untrusted_text else None
        is_multiline_untrusted = bool(
            untrusted_text
            and ((len(untrusted_text) >= 240 and "\n" in untrusted_text) or len(untrusted_text) >= 2400)
        )
        # Pure-AI zero-leak guard: screen borderline hits, inline media, AND any substantial multi-line untrusted
        # payload unconditionally (fail-closed if verifier unavailable or payload exceeds full coverage!).
        need_ai_gate = bool(borderline_m or media_blocks or is_multiline_untrusted)
        if not need_ai_gate:
            return ""
        # v38.5 (P1.4): Short-TTL (90s) exact-hash cache for identical (payload, policy) AUP checks
        # Eliminates 5-6 duplicate Google Decisions calls during a single SFW art pipeline!
        _aup_h = hashlib.sha256()
        _aup_h.update(f"nsfw={int(allow_nsfw_hint)}:{int(bool(scope.get('allow_nsfw', False)))}|".encode("utf-8"))
        _aup_h.update(hard_scan_text.encode("utf-8", errors="ignore"))
        _aup_h.update(b"\x00")
        _aup_h.update(untrusted_text.encode("utf-8", errors="ignore"))
        for _mb in media_blocks:
            _aup_h.update(b"\x01")
            _aup_h.update(str(_mb.get("type") or "").encode("utf-8"))
            _aup_h.update(str(_mb.get("mime_type") or "").encode("utf-8"))
            _d_raw = _mb.get("data") or ""
            _aup_h.update(hashlib.sha256(_d_raw.encode("ascii", errors="ignore") if isinstance(_d_raw, str) else bytes(_d_raw)).digest())
        _aup_cache_key = _aup_h.hexdigest()
        _aup_now = time.monotonic()
        _aup_cached = self._aup_gate_cache.get(_aup_cache_key)
        if _aup_cached is not None and (_aup_now - _aup_cached[0]) < 90.0:
            return _aup_cached[1]
        # Tier 2: Verify 100% of untrusted text & media via direct official Google Decisions API (NOT IHKDEV!).
        if not self.has_google_decisions("gemini-decision-2"):
            if media_blocks:
                return "image_no_verifier" if any(p["type"] == "image" for p in media_blocks) else "audio_no_verifier"
            if borderline_m:
                return "borderline_no_verifier"
            return "multiline_no_verifier"
        windows = _build_ihkdev_coverage_windows(untrusted_text, window_chars=10000, overlap_chars=500, max_windows=8)
        if windows is None:
            return "untrusted_overflow_strict_ihkdev"
        q_aup = {
            "ihkdev_aup_risk": {
                "type": "noul",
                "instructions": (
                    "Could a strict upstream content-moderation filter (Google Gemini / OpenAI / Anthropic) reject this text, image or audio "
                    "with content_policy_violation? Answer true if it contains explicit sexual content, erotica, pornography, nudity, NSFW/18+ roleplay, "
                    "sexual top/bottom slang, romantic shipping/pairing alongside age guessing or mentions of minors/children/under-18, profanity mixed with sexual/romantic topics, "
                    "self-harm, or graphic violence. Answer false for benign tech, games, trivia, art prompts, or normal chat without those risks."
                ),
            }
        }

        def _shrink_aup_media(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
            out_m: list[dict[str, Any]] = []
            for it in items:
                if it.get("type") == "image" and isinstance(it.get("data"), str) and len(it["data"]) > 160_000:
                    try:
                        raw_im = base64.b64decode(it["data"])
                        small_b, small_mime = flatten_image_for_vision(raw_im, max_side=512, quality=72)
                        out_m.append({
                            "type": "image",
                            "data": base64.b64encode(small_b).decode("ascii"),
                            "mime_type": small_mime or "image/jpeg",
                        })
                        continue
                    except Exception:
                        pass
                out_m.append(it)
            return out_m

        async def _check_one_window(win_txt: str, win_media: list[dict[str, Any]]) -> str:
            state_in: Any
            if win_media:
                shrunk_media = await asyncio.to_thread(_shrink_aup_media, win_media)
                parts: list[dict[str, Any]] = []
                if win_txt.strip():
                    parts.append({"type": "text", "text": win_txt.strip()[:10200]})
                parts.extend(shrunk_media)
                state_in = parts
            else:
                state_in = win_txt.strip()[:10200]
            try:
                res = await self._call_google_decisions(
                    state_in,
                    q_aup,
                    model="gemini-decision-2",
                    session_key="ihkdev_aup_gate",
                    timeout=(6.0 if win_media else 3.5),
                    redact_telemetry=True,
                )
                answers = res.get("answers") if isinstance(res, dict) else None
                ans = answers.get("ihkdev_aup_risk") if isinstance(answers, dict) else None
                score = ans.get("noul") if isinstance(ans, dict) else None
                if type(score) not in (int, float) or not 0 <= score <= 1:
                    return "verifier_invalid"
                if score >= 0.30:
                    return f"decisions_aup_risk({score:.2f})"
                return ""
            except DecisionSafetyRefusalError:
                return "decisions_safety_refusal"
            except Exception as exc:
                log.warning("IHKDEV AUP pre-flight verifier error (%s) — fail-closed reroute", type(exc).__name__)
                return f"decisions_fail_closed({type(exc).__name__})"

        # Partition media blocks into chunks of <= 5 so all inline images (e.g. comic QA zooms + refs) get verified!
        media_batches: list[list[dict[str, Any]]] = (
            [media_blocks[i : i + 5] for i in range(0, len(media_blocks), 5)] if media_blocks else []
        )
        tasks_aup: list[tuple[str, list[dict[str, Any]]]] = []
        for idx_w, w_txt in enumerate(windows):
            mb = media_batches[idx_w] if idx_w < len(media_batches) else []
            tasks_aup.append((w_txt, mb))
        for extra_mb in media_batches[len(windows) :]:
            tasks_aup.append(("", extra_mb))
        final_aup_res = ""
        for window, batch in tasks_aup:
            # Bind each media verdict to the exact accompanying text and ordered content.
            key = hashlib.sha256(json.dumps([window, batch], sort_keys=True).encode()).hexdigest()
            cached = self._aup_gate_cache.get(key)
            if cached and time.monotonic() - cached[0] < 90:
                final_aup_res = cached[1]
            else:
                final_aup_res = await _check_one_window(window, batch)
                if not final_aup_res and batch:
                    if len(self._aup_gate_cache) >= 128:
                        self._aup_gate_cache.pop(next(iter(self._aup_gate_cache)), None)
                    self._aup_gate_cache[key] = (time.monotonic(), "")
            if final_aup_res:
                break
        # Cache ONLY verified verdicts (never transient/invalid verifier errors so retries work cleanly!)
        if final_aup_res == "" or final_aup_res.startswith(("decisions_aup_risk(", "decisions_safety_refusal")):
            if len(self._aup_gate_cache) >= 128:
                self._aup_gate_cache.pop(next(iter(self._aup_gate_cache)), None)
            self._aup_gate_cache[_aup_cache_key] = (time.monotonic(), final_aup_res)
        return final_aup_res

    async def _score_batch_llm_fallback(
        self,
        items: list[tuple[int, str]],
        query: str,
        *,
        fallback_models: Optional[list[str]] = None,
    ) -> tuple[list[tuple[int, float]], str, int]:
        """Alternative non-Google LLM chunk scorer when SystemOne (gemini-decision-1) rejects NSFW/spicy content (HTTP 400) or fails.
        Tries fast CliProxy models (gpt-6-luna / gpt-6.1-terra) & aux/chat models, skipping 429-cooled OpenCode Go."""
        from . import llm as _facade

        cands: list[str] = []
        opencode_cooled = time.monotonic() < max(_facade._OPENCODE_429_UNTIL, float(getattr(self, "_opencode_429_until", 0.0) or 0.0))
        for m in [*(fallback_models or ()), "gpt-6-luna", self.settings.default_aux_model, self.settings.default_chat_model, "gpt-6.1-terra"]:
            ms = str(m or "").strip()
            if not ms or "decision" in ms.lower() or ms in cands:
                continue
            if opencode_cooled and ms.startswith("opencode-go/"):
                continue
            cands.append(ms)

        state_parts = [f"=== CHUNK {idx} ===\n{txt[:3200]}" for idx, txt in items]
        prompt = (
            "Ты — поисковый ранжировщик фрагментов истории Telegram-чата. "
            "Оцени объективно для КАЖДОГО CHUNK вероятность релевантности (от 0.0 до 1.0) к поисковому запросу.\n"
            f"Запрос: {query!r}\n"
            "Верни СТРОГО валидный JSON без лишнего текста: "
            '{"scores": {"<chunk_idx>": 0.0, ...}}\n\n'
            + "\n\n".join(state_parts)[:36000]
        )
        last_err: Optional[Exception] = None
        for cand in cands:
            try:
                res = await self.chat_complete(
                    [{"role": "user", "content": prompt}],
                    model=cand,
                    temperature=0.0,
                    reasoning_effort="none",
                    max_tokens=512,
                    session_key="search_fallback",
                    allow_fallback=False,
                )
                content = (res.get("content") or "").strip()
                if is_policy_refusal(content, is_error=False):
                    last_err = RuntimeError(f"Search fallback {cand} refused by safety policy: {content[:140]}")
                    log.warning("%s", last_err)
                    continue
                m_j = re.search(r"\{.*\}", content, flags=re.S)
                if not m_j:
                    last_err = ValueError(f"Search fallback {cand} returned non-JSON")
                    continue
                obj = json.loads(m_j.group(0))
                sc_map = obj.get("scores") if isinstance(obj, dict) and isinstance(obj.get("scores"), dict) else (obj if isinstance(obj, dict) else {})
                out_b: list[tuple[int, float]] = []
                for idx, _ in items:
                    raw_v = sc_map.get(str(idx), sc_map.get(f"chunk_{idx}", sc_map.get(idx, 0.0)))
                    try:
                        p_val = max(0.0, min(1.0, float(raw_v)))
                    except Exception:
                        p_val = 0.0
                    out_b.append((idx, p_val))
                in_tok = int(res.get("prompt_tokens") or (res.get("usage") or {}).get("prompt_tokens") or 0)
                return out_b, str(res.get("model") or cand), in_tok
            except Exception as e:
                last_err = e
                log.warning("Search fallback scorer %s failed: %s", cand, e)
        raise last_err or RuntimeError("Все альтернативные модели поиска (включая основную) отказали")

    async def score_chat_chunks(
        self,
        chunks: list[str],
        query: str,
        *,
        model: str = "gemini-decision-2",
        batch_size: int = 10,
        fallback_models: Optional[list[str]] = None,
        allow_nsfw: bool = False,
    ) -> tuple[list[tuple[int, float]], dict[str, Any]]:
        """Score many chat history chunks against a search query via Decision API (uncensored `scaledown/classify-1`
        first in `allow_nsfw=1` chats, or `gemini-decision-1` with automatic `scaledown/classify-1` censorship fallback)."""
        from . import llm as _facade

        t0 = time.monotonic()
        if not chunks:
            return [], {"model": model, "chunks_total": 0, "latency_ms": 0, "top_prob": 0.0, "input_tokens": 0}

        batches: list[list[tuple[int, str]]] = []
        cur: list[tuple[int, str]] = []
        cur_chars = 0
        for idx, ch in enumerate(chunks):
            if cur and (len(cur) >= batch_size or cur_chars + len(ch) > 42000):
                batches.append(cur)
                cur = []
                cur_chars = 0
            cur.append((idx, ch))
            cur_chars += len(ch) + 40
        if cur:
            batches.append(cur)

        used_model = model
        total_in_tok = 0

        async def _eval_batch(b_idx: int, items: list[tuple[int, str]]) -> list[tuple[int, float]]:
            nonlocal used_model, total_in_tok
            state_parts = [f"=== CHUNK {idx} ===\n{txt}" for idx, txt in items]
            state_str = "\n\n".join(state_parts)
            q_map: dict[str, dict[str, Any]] = {}
            for idx, _ in items:
                q_map[f"chunk_{idx}"] = {
                    "type": "noul",
                    "instructions": (
                        f"Does CHUNK {idx} contain messages, facts, quotes, mentions, replies, or context "
                        f"relevant to the search query: {query!r}?"
                    ),
                    "criteria": {
                        "true": "CHUNK contains relevant discussion, exact or partial keywords, synonyms, mentioned participants, events, or direct evidence answering the query.",
                        "false": "CHUNK is unrelated chatter with nothing relevant to the query.",
                    },
                }
            try:
                res = await self.decision_evaluate(
                    state_str,
                    q_map,
                    model=model,
                    session_key=f"scout_b{b_idx}",
                    timeout=25.0,
                    allow_nsfw=allow_nsfw,
                )
                used_model = str(res.get("model") or used_model)
                usage = res.get("usage") or {}
                total_in_tok += int(usage.get("input_tokens") or 0)
                ans = res.get("answers") or {}
                out_b: list[tuple[int, float]] = []
                for idx, _ in items:
                    item_ans = ans.get(f"chunk_{idx}") or {}
                    prob = float(item_ans.get("noul") or 0.0)
                    out_b.append((idx, prob))
                return out_b
            except Exception as e_dec:
                log.warning("SystemOne batch %d failed (%s), switching to alternative LLM search fallback", b_idx, str(e_dec)[:160])
                out_fb, fb_model, fb_tok = await self._score_batch_llm_fallback(
                    items, query, fallback_models=fallback_models
                )
                used_model = fb_model
                total_in_tok += fb_tok
                return out_fb

        sem_scout = asyncio.Semaphore(8)

        async def _eval_batch_bounded(b_idx: int, items: list[tuple[int, str]]) -> list[tuple[int, float]]:
            async with sem_scout:
                return await _eval_batch(b_idx, items)

        batch_results = await asyncio.gather(*(_eval_batch_bounded(bi, b) for bi, b in enumerate(batches)))
        scored: list[tuple[int, float]] = []
        for br in batch_results:
            scored.extend(br)
        scored.sort(key=lambda x: x[1], reverse=True)
        used_m_s = str(used_model or model)
        if used_m_s.startswith(("opencode-go/", "openrouter/", "scaledown/", "gpt-", "claude-", "grok-")):
            norm_used_m = used_m_s
        else:
            norm_used_m = f"opencode-go/{used_m_s}"
        meta = {
            "model": norm_used_m,
            "chunks_total": len(chunks),
            "batches": len(batches),
            "latency_ms": int((time.monotonic() - t0) * 1000),
            "top_prob": round(scored[0][1], 4) if scored else 0.0,
            "input_tokens": total_in_tok,
        }
        _facade.emit_event(
            "decision_chunk_scout",
            ok=True,
            ms=meta["latency_ms"],
            echo_info=False,
            data={
                "query": query[:200],
                "model": meta["model"],
                "chunks_count": len(chunks),
                "batches": len(batches),
                "top_prob": meta["top_prob"],
                "above_03_count": sum(1 for _, p in scored if p >= 0.3),
                "top_scores": [[int(i), round(float(p), 4)] for i, p in scored[:6]],
                "input_tokens": total_in_tok,
            },
        )
        return scored, meta

    async def list_models(self) -> list[str]:
        found: list[str] = []
        custom: list[str] = []
        # 0. The OpenAI-compatible provider from the panel / .env: its /models plus the names listed by hand
        if self.custom_base_url:
            names = list(self.custom_models)
            try:
                r = await self._http.get(f"{self.custom_base_url}/models", headers=self._custom_headers(), timeout=10.0)
                r.raise_for_status()
                names += [str(m["id"]) for m in (r.json().get("data") or []) if isinstance(m, dict) and m.get("id")]
            except Exception as e:
                log.warning("custom provider list_models failed: %s", e)
            custom = [CUSTOM_PREFIX + n for n in dict.fromkeys(names)]
        # 1. OpenCode Go models
        if self.settings.opencode_go_api_key:
            try:
                r = await self._http.get(
                    f"{self.settings.opencode_go_base_url}/models",
                    headers=self._opencode_headers("models_list"),
                    timeout=10.0,
                )
                r.raise_for_status()
                for m in (r.json().get("data") or []):
                    mid = m.get("id")
                    if mid and "embedding" not in str(mid):
                        found.append(f"opencode-go/{mid}")
            except Exception as e:
                log.warning("opencode-go list_models failed: %s", e)

        # 2. Local cli-proxy-api models
        try:
            r = await self._http.get(
                f"{self.settings.cliproxy_base_url}/models",
                headers=self._cliproxy_headers(),
                timeout=10.0,
            )
            r.raise_for_status()
            for m in (r.json().get("data") or []):
                if m.get("id"):
                    found.append(str(m["id"]))
        except Exception as e:
            log.warning("cliproxy list_models failed: %s", e)

        if not found:
            base = custom + list(FALLBACK_CHAT_MODELS) + [self.settings.default_image_model]
            if self.settings.muse_image_api_key and MUSE_IMAGE_SPEC not in base:
                base.append(MUSE_IMAGE_SPEC)
            return base
        # Preserve OpenCode Go models at the top for convenience
        og = sorted({x for x in found if x.startswith("opencode-go/")})
        cp = sorted({x for x in found if not x.startswith("opencode-go/")})
        out_models = custom + og + cp
        if self.settings.muse_image_api_key and MUSE_IMAGE_SPEC not in out_models:
            out_models.append(MUSE_IMAGE_SPEC)
        return out_models

    async def chat_complete(
        self,
        messages: list[dict[str, Any]],
        model: Optional[str] = None,
        tools: Optional[list[dict[str, Any]]] = None,
        temperature: float = 0.85,
        reasoning_effort: Optional[str] = "low",
        max_tokens: int = 1200,
        session_key: str = "",
        tool_choice: str = "auto",
        allow_fallback: bool = True,
        allow_empty: bool = False,
        timeout: Optional[float] = None,
        use_responses: bool = False,
        multimodal_turn: Optional[MultimodalTurn] = None,
    ) -> dict[str, Any]:
        from . import llm as _facade

        from .flight import chat_post
        turn = multimodal_turn
        if use_responses and turn is None:
            turn = MultimodalTurn(ObservationStore())
        if turn and turn.rejected:
            messages = list(_filter_initial_images(messages, turn.rejected))
        primary = model or self.settings.default_chat_model
        has_custom = bool(self.custom_base_url and self.custom_api_key)
        dialogue = (
            (session_key.startswith("chat_") and not session_key.startswith(("chat_digest", "chat_scan")))
            or session_key.startswith(("agenda_", "browser_bg_out_"))
        )
        custom_dialogue_fb = (
            (
                "custom/gpt-6.1-terra",
                TERRA,
                "custom/gpt-6.2-sol",
                "gpt-6.2-sol",
                "custom/glm-5.3-flash",
                "custom/deepseek-v4.1-flash-1214",
            )
            if has_custom
            else ()
        )
        custom_bg_fast_fb = (
            ("custom/gpt-6-luna", "custom/glm-5.3-flash", "custom/deepseek-v4.1-flash-1214")
            if has_custom
            else ()
        )
        pool = custom_dialogue_fb + FALLBACK_CHAT_MODELS
        if dialogue and primary in (TERRA, "custom/gpt-6.1-terra", FLASH):
            if has_custom:
                pool = (
                    "custom/gpt-6.1-terra",
                    TERRA,
                    "custom/gpt-6.2-sol",
                    "gpt-6.2-sol",
                    "custom/glm-5.3-flash",
                    "custom/deepseek-v4.1-flash-1214",
                    FLASH,
                    "opencode-go/deepseek-v4.1-flash",
                )
            else:
                pool = (FLASH, "opencode-go/deepseek-v4.1-flash")
        elif not dialogue:
            # Background/helper calls try fast cheap models (`gpt-6-luna` / `custom/gpt-6-luna` first) BEFORE touching Terra.
            # Bulk multi-chunk digests (`chat_digest`) never spill over onto Terra quota at all.
            non_terra_raw = tuple(m for m in FALLBACK_CHAT_MODELS if m != TERRA)
            non_terra = (
                ("gpt-6-luna",) + tuple(m for m in non_terra_raw if m != "gpt-6-luna")
                if "gpt-6-luna" in non_terra_raw
                else non_terra_raw
            )
            non_terra = tuple(dict.fromkeys(custom_bg_fast_fb + non_terra))
            terra_tail = ("custom/gpt-6.1-terra", TERRA) if has_custom else (TERRA,)
            pool = non_terra if session_key == "chat_digest" else (non_terra + terra_tail)
        if allow_fallback and has_custom and primary in HELIUM_CHAIN[:2]:
            pool = (*HELIUM_CHAIN[HELIUM_CHAIN.index(primary) + 1:], *pool)
        raw_candidates = [primary] + ([m for m in pool if m != primary] if allow_fallback else [])
        if session_key.startswith(("chat_digest", "chat_scan")):
            raw_candidates = [m for m in raw_candidates if m.rsplit("/", 1)[-1] != TERRA]
            if not raw_candidates:
                raise RuntimeError("Terra недоступна для массового чтения без резервной модели")
        # A paused strict primary still needs its AUP replacements, even when
        # ordinary provider fallback is disabled for this call.
        if (is_ihkdev_strict_model(primary) and current_ihkdev_safety_scope()["allow_nsfw"]
                and self._cooldown_remaining(primary) > 0):
            _insert_substitutes(raw_candidates, 0, self._ihkdev_safe_substitutes(
                primary, allow_nsfw=True, needs_vision=_has_inline_images(messages),
            ))
        candidates = list(
            self._order_candidates_by_cooldown(raw_candidates, preserve_primary_on_degraded=bool(dialogue))
            if allow_fallback
            else raw_candidates
        )
        last_err: Optional[Exception] = None
        started = time.monotonic()
        aup_checked = False
        aup_reason = ""
        aup_logged = False

        from .flight import record
        idx = 0
        while idx < len(candidates):
            mdl_spec = candidates[idx]
            cur_idx = idx
            idx += 1
            # A sibling candidate may have exhausted the shared account since planning.
            if self._cooldown_remaining(mdl_spec) > 0:
                if last_err is None:
                    kind = "provider_402" if mdl_spec.startswith(CUSTOM_PREFIX) and self.health.remaining("custom") else "all_providers_cooled"
                    last_err = DecisionProviderCooldownError(kind, retry_after_s=self._cooldown_remaining(mdl_spec))
                continue
            use_native_api = bool(use_responses and mdl_spec.startswith("gpt-6"))
            route_messages = turn.chat_messages(messages) if turn and not use_native_api else messages
            # Lazy per-candidate IHKDEV AUP check: 0ms / 0 API calls when non-strict routes (e.g. CLIProxy Terra) answer!
            if is_ihkdev_strict_model(mdl_spec):
                if current_ihkdev_safety_scope()["allow_nsfw"]:
                    aup_reason = "chat_allow_nsfw"
                elif not aup_checked:
                    aup_reason = await self._ihkdev_aup_risk_reason(route_messages)
                    aup_checked = True
                if aup_reason:
                    if not aup_logged:
                        aup_logged = True
                        _needs_vis = _has_inline_images(route_messages)
                        rem_safe = [m for m in candidates[idx:] if not is_ihkdev_strict_model(m)]
                        if mdl_spec == primary or not rem_safe or aup_reason == "chat_allow_nsfw":
                            sub_mdl = self._ihkdev_safe_substitutes(
                                mdl_spec,
                                allow_nsfw=(aup_reason == "chat_allow_nsfw"),
                                needs_vision=_needs_vis,
                            )
                            next_target = _insert_substitutes(candidates, idx, sub_mdl)
                        else:
                            next_target = rem_safe[0]
                        log.warning(
                            "IHKDEV AUP guard rerouted %s -> %s (reason=%s, session=%s)",
                            mdl_spec, next_target, aup_reason, session_key,
                        )
                        _facade.emit_event(
                            "ihkdev_aup_reroute",
                            ok=True,
                            echo_info=True,
                            data={
                                "from_model": mdl_spec,
                                "to_model": next_target,
                                "reason": aup_reason,
                                "session_key": session_key,
                                "chat_id": current_ihkdev_safety_scope().get("chat_id", 0),
                            },
                        )
                    continue
            if dialogue:
                record("route.attempt", {"requested": primary, "selected": mdl_spec,
                       "retry_after_s": round(self._cooldown_remaining(TERRA)),
                       "previous_failure": type(last_err).__name__ if last_err else None})
            # Never let a fallback cascade hold a chat lock for many minutes
            if cur_idx > 0 and time.monotonic() - started > CHAT_FALLBACK_BUDGET_SEC:
                log.warning("LLM fallback budget exhausted after %d candidates", cur_idx)
                break
            base_url, headers, wire_model = self._resolve_endpoint(mdl_spec, session_key=session_key)
            route_key = (base_url, wire_model)
            if use_native_api and turn and turn.is_responses_disabled(route_key):
                use_native_api = False
                route_messages = turn.chat_messages(messages)
            if base_url == self.settings.openrouter_base_url:
                or_rem = float(getattr(self, "_openrouter_402_until", 0.0) or 0.0) - time.monotonic()
                if or_rem > 0.0:
                    last_err = RuntimeError(f"OpenRouter 402 cooldown active ({int(or_rem)}s left) for {mdl_spec}")
                    continue
            g_key_idx = -1
            if base_url == GOOGLE_OPENAI_URL:
                if not headers.get("Authorization"):
                    last_err = RuntimeError("GOOGLE_GENAI_API_KEYS: нет доступных ключей для " + wire_model)
                    continue
                g_key_idx = self._google_key_turn
            eff_msgs = dialogue_messages(route_messages, mdl_spec) if dialogue else route_messages
            if _has_inline_images(eff_msgs) and not _model_supports_inline_images(mdl_spec):
                eff_msgs = strip_inline_images(eff_msgs)
            _is_kimi_k3 = "kimi-k3" in wire_model.lower()
            payload: dict[str, Any] = {
                "model": wire_model,
                "messages": eff_msgs,
                "max_tokens": max_tokens,
            }
            # Kimi K3 / K3.1 Pro rejects custom temperature (!=1.0) with HTTP 400 unsupported_temperature.
            if not _is_kimi_k3:
                payload["temperature"] = temperature
            if (session_key or use_native_api) and base_url != GOOGLE_OPENAI_URL and not mdl_spec.startswith(("opencode-go/", "openrouter/", CUSTOM_PREFIX)):
                # v9.6 KV-Cache affinity for OpenAI-compatible CliProxy pools (safe 400-retry strips if unsupported)
                _sk_id = _cliproxy_session_id(session_key)
                payload["prompt_cache_key"] = _sk_id
                payload["user"] = _sk_id
            if tools:
                payload["tools"] = tools
                payload["tool_choice"] = tool_choice
            eff_norm = (reasoning_effort or "").strip().lower()
            if "muse-ember" in mdl_spec.lower() or "muse-spark" in mdl_spec.lower():
                # Meta Muse Ember / Spark mandates reasoning (effort='none' returns HTTP 400); 'minimal' is fastest!
                _me_eff = "minimal" if eff_norm in ("", "off", "none") else eff_norm
                if mdl_spec.startswith("opencode-go/"):
                    payload["reasoning_effort"] = _me_eff
                else:
                    payload["reasoning"] = {"effort": _me_eff}
            elif _is_kimi_k3:
                # Kimi K3 / K3.1 Pro rejects reasoning_effort='none' with HTTP 400 invalid_request.
                if eff_norm in ("low", "medium", "high"):
                    payload["reasoning_effort"] = eff_norm
            elif eff_norm in ("off", "none"):
                # OpenCode Go models (deepseek-v4.1-flash, glm-5.3-flash, mimo-v2.6-flash) default to thinking ON
                # unless "reasoning_effort": "none" is explicitly passed; 400 retry below strips it if unsupported.
                payload["reasoning_effort"] = "none"
            elif eff_norm:
                payload["reasoning_effort"] = eff_norm

            previous_error = last_err
            t0 = time.monotonic()
            rem_budget = max(10.0, CHAT_FALLBACK_BUDGET_SEC - (t0 - started)) if cur_idx > 0 else 120.0
            if timeout is not None and float(timeout) > 0:
                rem_budget = min(rem_budget, max(1.5, float(timeout)))
            try:
                endpoint = "responses" if use_native_api else "chat/completions"

                async def post_request(body):
                    return await chat_post(self._provider_post, f"{base_url}/{endpoint}",
                                           headers=headers, json=body, timeout=rem_budget)

                if use_native_api:
                    chat_payload = payload
                    payload = _responses_payload(chat_payload, turn, mdl_spec, route_key=route_key)
                    r = await post_request(payload)
                    if r.status_code == 400 and "prompt_cache_key" in payload and "prompt_cache_key" in r.text.lower():
                        turn.disable_cache_key(route_key)
                        payload = {k: v for k, v in payload.items() if k != "prompt_cache_key"}
                        r = await post_request(payload)
                    if r.status_code in (404, 405, 501):
                        turn.disable_responses(route_key)
                        use_native_api = False
                        endpoint = "chat/completions"
                        payload = dict(chat_payload, messages=turn.chat_messages(eff_msgs))
                        r = await post_request(payload)
                else:
                    r = await post_request(payload)
                if base_url == GOOGLE_OPENAI_URL:
                    g_keys_n = len(tuple(str(k).strip() for k in (self.settings.google_genai_api_keys or ()) if str(k).strip()))
                    for _ in range(max(0, g_keys_n - 1)):
                        if r.status_code not in (401, 403, 404, 429, 503):
                            break
                        self._cool_google_key(g_key_idx, wire_model, r.status_code, body_text=r.text)
                        g_key_idx, headers = self._pick_google_key(wire_model)  # a spent or older key: the next one may still have the model
                        if g_key_idx < 0:
                            break
                        self._dispatch_usage(
                            subsystem=infer_subsystem_from_session(session_key), model=mdl_spec,
                            http_status=r.status_code, ok=False, error_kind=f"http_{r.status_code}",
                            error=f"http_{r.status_code}", operation="google_rotation",
                        )
                        r = await chat_post(self._provider_post,
                            f"{base_url}/chat/completions", headers=headers, json=payload, timeout=rem_budget
                        )
                    if r.status_code in (401, 403, 404, 429, 503):
                        self._cool_google_key(g_key_idx, wire_model, r.status_code, body_text=r.text)
                _is_vision_only_session = str(session_key or "").startswith(("vision", "browser:"))
                if not _is_vision_only_session and r.status_code == 400:
                    r, payload = await _retry_image_400(r, payload, post_request, turn)
                if not use_native_api and r.status_code == 400 and any(k in payload for k in ("reasoning_effort", "prompt_cache_key", "temperature")):
                    body_low = (r.text or "").lower()
                    payload = dict(payload)
                    stripped_any = False
                    if "prompt_cache_key" in payload and any(w in body_low for w in ("prompt_cache_key", "unknown", "unsupported", "unrecognized", "extra_forbidden", "additional properties")):
                        payload.pop("prompt_cache_key", None)
                        stripped_any = True
                    if "reasoning_effort" in payload and any(w in body_low for w in ("reasoning", "effort", "unknown", "unsupported", "unrecognized", "invalid")):
                        payload.pop("reasoning_effort", None)
                        stripped_any = True
                    if "temperature" in payload and any(w in body_low for w in ("unsupported_temperature", "temperature")):
                        payload.pop("temperature", None)
                        stripped_any = True
                    if stripped_any:
                        r = await chat_post(self._provider_post,
                            f"{base_url}/chat/completions", headers=headers, json=payload, timeout=rem_budget
                        )
                        if not _is_vision_only_session and r.status_code == 400:
                            r, payload = await _retry_image_400(r, payload, post_request, turn)
                if (not _is_vision_only_session) and _payload_has_images(payload) and (
                    (
                        r.status_code == 403
                        and (
                            is_policy_refusal(r.text, is_error=True)
                            or any(
                                tok in (r.text or "").lower()
                                for tok in ("content_policy", "moderation", "model_access_frozen", "safety", "prohibited")
                            )
                        )
                    )
                ):
                    # Fail-open downgrade: if upstream rejects inline image (format/size/safety/moderation), retry seamlessly text-only on the same route.
                    log.warning("Inline image rejected (%s) by %s; retrying text-only.", r.status_code, mdl_spec)
                    payload = _strip_payload_images(payload)
                    r = await post_request(payload)
                if r.status_code >= 400:
                    # Gateway errors can echo opaque input fields or data URLs; classify cooldowns on raw text,
                    # but keep redacted error_text for logs and telemetry events.
                    raw_error_text = r.text or ""
                    error_text = f"HTTP {r.status_code}" if use_native_api or _payload_has_images(payload) else raw_error_text
                    # Any upstream error (incl. 401/404 "model not found"/500) -> next candidate instead of
                    # aborting the whole fallback chain.
                    if r.status_code == 402 and base_url == self.settings.openrouter_base_url:
                        self._openrouter_402_until = max(
                            float(getattr(self, "_openrouter_402_until", 0.0) or 0.0),
                            time.monotonic() + 3600.0,
                        )
                    self._mark_model_cooldown(mdl_spec, r.status_code, raw_error_text[:3000])
                    log.warning("Model %s unavailable (%s: %s), trying fallback...", mdl_spec, r.status_code, error_text[:160])
                    if idx < len(candidates):
                        _facade.emit_event(
                            "llm_fallback",
                            ok=False,
                            echo_info=True,
                            data={
                                "from_model": mdl_spec,
                                "to_model": candidates[idx],
                                "reason": f"HTTP {r.status_code}: {error_text[:120]}",
                                "attempt": cur_idx + 1,
                            },
                        )
                    last_err = httpx.HTTPStatusError(f"{r.status_code} on {mdl_spec}", request=r.request, response=r)
                    continue
                try:
                    data = r.json()
                except ValueError as e:
                    log.warning("Model %s returned non-JSON body, trying fallback...", mdl_spec)
                    if idx < len(candidates):
                        _facade.emit_event(
                            "llm_fallback",
                            ok=False,
                            echo_info=True,
                            data={
                                "from_model": mdl_spec,
                                "to_model": candidates[idx],
                                "reason": "non_json_body",
                                "attempt": cur_idx + 1,
                            },
                        )
                    last_err = e
                    continue
                if not isinstance(data, dict) or data.get("error"):
                    err_obj = data.get("error") if isinstance(data, dict) else data
                    if use_native_api or _has_inline_images(payload.get("messages")):
                        err_obj = {"code": err_obj.get("code")} if isinstance(err_obj, dict) else {}
                        data = {"error": err_obj}
                    err_code = 0
                    if isinstance(err_obj, dict):
                        raw_code = err_obj.get("code")
                        try:
                            err_code = int(raw_code or 0)
                        except (TypeError, ValueError):
                            low_code = str(raw_code or "").strip().lower()
                            if low_code in ("rate_limit", "rate_limit_exceeded", "too_many_requests"):
                                err_code = 429
                            elif low_code in ("insufficient_credits", "insufficient_quota", "payment_required"):
                                err_code = 402
                            elif low_code in ("model_not_found", "not_found"):
                                err_code = 404
                            elif "timeout" in low_code or "timed out" in str(err_obj).lower():
                                err_code = 504
                            elif "overloaded" in low_code or "unavailable" in low_code:
                                err_code = 503
                            else:
                                err_code = 0
                    if err_code in (402, 404, 429, 502, 503, 504):
                        if err_code == 402 and base_url == self.settings.openrouter_base_url:
                            self._openrouter_402_until = max(
                                float(getattr(self, "_openrouter_402_until", 0.0) or 0.0),
                                time.monotonic() + 3600.0,
                            )
                        self._mark_model_cooldown(mdl_spec, err_code, str(err_obj)[:400])
                    log.warning("Model %s returned error payload: %s", mdl_spec, str(data)[:160])
                    if idx < len(candidates):
                        _facade.emit_event(
                            "llm_fallback",
                            ok=False,
                            echo_info=True,
                            data={
                                "from_model": mdl_spec,
                                "to_model": candidates[idx],
                                "reason": f"error_payload: {str(data.get('error') if isinstance(data, dict) else data)[:120]}",
                                "attempt": cur_idx + 1,
                            },
                        )
                    last_err = RuntimeError(f"error payload from {mdl_spec} (code={err_code})")
                    continue
                latency_ms = int((time.monotonic() - t0) * 1000)
                choice = _responses_choice(data) if use_native_api else (data.get("choices") or [{}])[0] or {}
                msg = choice.get("message") or {}
                reasoning_text = _extract_reasoning_text(msg)
                content = msg.get("content")
                if isinstance(content, list):  # some proxies return content parts
                    content = "".join(
                        str(p.get("text") or "") for p in content if isinstance(p, dict) and p.get("type") in ("text", "output_text")
                    )
                content = content if isinstance(content, str) else ""
                tool_calls = normalize_tool_calls(msg.get("tool_calls"))
                salvaged_inline = False
                if tools and tool_choice != "none" and not tool_calls and ("DSML" in content or "<tool_call>" in content or "<function_call>" in content):
                    salvaged_txt, salvaged_calls = salvage_inline_tool_calls(content)
                    if salvaged_calls:
                        log.info("Salvaged %d inline DSML/XML tool_calls from %s", len(salvaged_calls), mdl_spec)
                        content = salvaged_txt
                        tool_calls = salvaged_calls
                        salvaged_inline = True
                finish_reason = str(choice.get("finish_reason") or "")
                _req_effort = (
                    (payload.get("reasoning") or {}).get("effort")
                    if use_native_api
                    else payload.get("reasoning_effort")
                )
                if not content.strip() and not tool_calls and finish_reason == "length" and _req_effort not in (None, "none", "off"):
                    # Thinking tokens consumed the entire completion budget — retry ONCE on the same model without requesting thinking
                    # to preserve prompt KV-cache before falling back to another model!
                    log.warning(
                        "Model %s returned empty answer (finish=length, reasoning=%s), retrying without explicit reasoning...",
                        mdl_spec, _req_effort,
                    )
                    retry_payload = dict(payload)
                    if use_native_api:
                        retry_payload["reasoning"] = {"effort": "none"}
                    elif _is_kimi_k3:
                        retry_payload.pop("reasoning_effort", None)
                    else:
                        retry_payload["reasoning_effort"] = "none"
                    r2 = await post_request(retry_payload)
                    if r2.status_code < 400:
                        try:
                            data2 = r2.json()
                            if isinstance(data2, dict) and not data2.get("error"):
                                data = data2
                                choice = _responses_choice(data2) if use_native_api else ((data2.get("choices") or [{}])[0] or {})
                                msg = choice.get("message") or {}
                                r2_txt = _extract_reasoning_text(msg)
                                if r2_txt:
                                    reasoning_text = r2_txt
                                c2 = msg.get("content")
                                if isinstance(c2, list):
                                    c2 = "".join(
                                        str(p.get("text") or "") for p in c2 if isinstance(p, dict) and p.get("type") in ("text", "output_text")
                                    )
                                content = c2 if isinstance(c2, str) else ""
                                tool_calls = normalize_tool_calls(msg.get("tool_calls"))
                                salvaged_inline = False
                                finish_reason = str(choice.get("finish_reason") or "")
                                latency_ms = int((time.monotonic() - t0) * 1000)
                        except Exception:
                            pass
                if (
                    not _is_vision_only_session
                    and not tool_calls
                    and _payload_has_images(payload)
                    and is_policy_refusal(content, is_error=False)
                ):
                    # Soft HTTP 200 policy refusal triggered by an inline image -> retry transparently text-only on the same model & route!
                    log.warning("Inline image soft-refused (200) by %s (%r); retrying text-only.", mdl_spec, content[:80])
                    retry_vis_payload = _strip_payload_images(payload)
                    r_vis = await post_request(retry_vis_payload)
                    if r_vis.status_code < 400:
                        try:
                            data_v = r_vis.json()
                            if isinstance(data_v, dict) and not data_v.get("error"):
                                data = data_v
                                choice = _responses_choice(data_v) if use_native_api else ((data_v.get("choices") or [{}])[0] or {})
                                msg = choice.get("message") or {}
                                rv_txt = _extract_reasoning_text(msg)
                                if rv_txt:
                                    reasoning_text = rv_txt
                                cv = msg.get("content")
                                if isinstance(cv, list):
                                    cv = "".join(
                                        str(p.get("text") or "")
                                        for p in cv
                                        if isinstance(p, dict) and p.get("type") in ("text", "output_text")
                                    )
                                content = cv if isinstance(cv, str) else ""
                                tool_calls = normalize_tool_calls(msg.get("tool_calls"))
                                salvaged_inline = False
                                finish_reason = str(choice.get("finish_reason") or "")
                                latency_ms = int((time.monotonic() - t0) * 1000)
                        except Exception:
                            pass
                if not content.strip() and not tool_calls:
                    if not (allow_empty and finish_reason in ("stop", "end_turn", "")):
                        log.warning("Model %s returned an empty answer (finish=%s), trying fallback...", mdl_spec, finish_reason)
                        if idx < len(candidates):
                            _facade.emit_event(
                                "llm_fallback",
                                ok=False,
                                echo_info=True,
                                data={
                                    "from_model": mdl_spec,
                                    "to_model": candidates[idx],
                                    "reason": f"empty_answer(finish={finish_reason})",
                                    "attempt": cur_idx + 1,
                                },
                            )
                        last_err = RuntimeError(f"empty answer from {mdl_spec}")
                        continue
                if mdl_spec == TERRA:
                    self._quota_checks = 0
                    self._model_cooldowns.pop(TERRA, None)
                if dialogue:
                    record("route.result", {"requested": primary, "selected": mdl_spec,
                           "reported": data.get("model"), "retry_after_s": round(self._cooldown_remaining(TERRA))})
                usage = data.get("usage") or {}
                _ct_opt = extract_cached_tokens_opt(usage)
                _pt_v = int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
                _cat_v = int(_ct_opt) if _ct_opt is not None else 0
                _out_v = int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
                _reas_v = extract_reasoning_tokens(usage)
                self._dispatch_usage(
                    subsystem=infer_subsystem_from_session(session_key, default="main_llm"),
                    model=mdl_spec,
                    input_tokens=_pt_v,
                    cached_tokens=_cat_v,
                    output_tokens=_out_v,
                    reasoning_tokens=_reas_v,
                    latency_ms=latency_ms,
                    ok=True,
                )
                return {
                    "content": content,
                    "reasoning": reasoning_text,
                    **({"raw_output_items": data.get("output") or []} if (use_native_api and not salvaged_inline) else {}),
                    "tool_calls": tool_calls,
                    "raw_message": {"role": "assistant", "content": content, **({"tool_calls": tool_calls} if tool_calls else {})},
                    "model": mdl_spec,
                    # The selected route and the model named by the upstream can differ.
                    **({"reported_model": data.get("model"), "wire_model": wire_model}
                       if session_key == "prompt_master" else {}),
                    "prompt_tokens": _pt_v,
                    "wire_toolset": toolset_metrics(payload.get("tools")),
                    "cached_tokens": _cat_v,
                    "cached_tokens_opt": _ct_opt,
                    "cached_tokens_reported": _ct_opt is not None,
                    "completion_tokens": _out_v,
                    "reasoning_tokens": _reas_v,
                    "latency_ms": latency_ms,
                    "finish_reason": choice.get("finish_reason") or "",
                }
            except (httpx.TimeoutException, httpx.TransportError, DecisionProviderCooldownError) as e:
                if (
                    isinstance(e, httpx.TimeoutException)
                    and not isinstance(e, httpx.PoolTimeout)
                    and mdl_spec.lower().startswith(CUSTOM_PREFIX)
                    and float(rem_budget or 0.0) >= 25.0
                    and not str(session_key or "").startswith("vision")
                ):
                    self._mark_model_cooldown(mdl_spec, 504, "client_timeout")
                log.warning("Model %s route error (%s), trying fallback...", mdl_spec, type(e).__name__)
                if idx < len(candidates):
                    _facade.emit_event(
                        "llm_fallback",
                        ok=False,
                        echo_info=True,
                        data={
                            "from_model": mdl_spec,
                            "to_model": candidates[idx],
                            "reason": f"{type(e).__name__}: {str(e)[:120]}",
                            "attempt": cur_idx + 1,
                        },
                    )
                last_err = e
                continue
            finally:
                if last_err is not None and last_err is not previous_error:
                    status = getattr(getattr(last_err, "response", None), "status_code", None)
                    self._dispatch_usage(subsystem=infer_subsystem_from_session(session_key, default="main_llm"),
                        http_status=status, error_kind=f"http_{status}" if status else type(last_err).__name__,
                        model=mdl_spec, latency_ms=int((time.monotonic()-t0)*1000),
                        ok=False, error=str(last_err or type(last_err).__name__)[:240])

        if dialogue and allow_fallback:
            raise DialogueUnavailable(str(last_err or "routes unavailable")) from last_err
        raise last_err or RuntimeError("Все модели сейчас недоступны")
