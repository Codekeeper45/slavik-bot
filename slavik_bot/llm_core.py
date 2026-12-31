"""LLMClient layer: LLMCore (extracted from llm.py in v40.5 W3)."""
from __future__ import annotations

from .llm_base import (
    Any,
    CUSTOM_PREFIX,
    DEFAULT_TTS_MODELS,
    DecisionProviderCooldownError,
    FALLBACK_CHAT_MODELS,
    FLASH,
    GOOGLE_OPENAI_URL,
    GeminiTTSClient,
    HELIUM_CHAIN,
    MUSE_IMAGE_SPEC,
    Optional,
    OrderedDict,
    ProviderHealth,
    Settings,
    TERRA,
    _DEPRECATED_OPENCODE_MODEL_MAP,
    _cliproxy_session_id,
    _insert_substitutes,
    _opencode_cooldown_duration,
    _parse_custom_down,
    _parse_ikhdev_usage_probes,
    asyncio,
    current_ihkdev_safety_scope,
    current_scope,
    hashlib,
    httpx,
    ihkdev_permissive_substitutes,
    is_allowed_on_free_google_keys,
    is_ihkdev_strict_model,
    log,
    re,
    time,
    uuid,
)


class LLMCore:
    def __init__(self, settings: Settings):
        self.settings = settings
        self._http = httpx.AsyncClient(timeout=httpx.Timeout(120.0, connect=15.0))
        self._default_opencode_session = "ses_slavik_" + uuid.uuid4().hex[:12]
        self._img_safety_cache: "OrderedDict[str, dict[str, Any]]" = OrderedDict()
        tts_models = tuple(dict.fromkeys([settings.gemini_tts_model, *DEFAULT_TTS_MODELS]))
        self.gemini_tts = GeminiTTSClient(settings.google_genai_api_keys, self._http, models=tts_models)
        self._stt_key_idx = 0
        self._audio_proxy_cooldown_until: float = 0.0
        self._decisions_402_until = 0.0
        self._openrouter_402_until: float = 0.0
        self._decision_settings = None
        self._quota_checks = 0
        self._model_cooldowns: dict[str, tuple[float, str]] = {}
        self._custom_down_models: set[str] = set()
        self._custom_probe_down_models: set[str] = set()
        self._custom_degraded_models: set[str] = set()
        self._custom_live_models: set[str] = set()
        self._custom_gateway_down_until: float = 0.0
        self._custom_generation = 0
        self._custom_live_updated_mono = self._custom_down_updated_mono = self._custom_probe_updated_mono = 0.0
        self._custom_status_last_err: str = ""
        self._usage_cb: Optional[Any] = None
        self._aup_gate_cache: dict[str, tuple[float, str]] = {}
        self.health = ProviderHealth()
        self._google_key_cooldowns = self.health.google_keys
        self.configure_custom_provider()

    def configure_custom_provider(self, base_url: str = "", api_key: str = "", models: str = "") -> None:
        """The OpenAI-compatible provider: panel values (SQLite) first, then .env. Specs `custom/<model>` go there."""
        st = self.settings
        self._custom_generation += 1
        previous = (getattr(self, "custom_base_url", None), getattr(self, "custom_api_key", None))
        self.custom_base_url = str(base_url or getattr(st, "custom_llm_base_url", "") or "").strip().rstrip("/")
        self.custom_api_key = str(api_key or getattr(st, "custom_llm_api_key", "") or "").strip()
        raw = str(models or getattr(st, "custom_llm_models", "") or "")
        self.custom_models_raw = raw
        self.custom_models = list(dict.fromkeys(m.strip() for m in raw.replace("\n", ",").split(",") if m.strip()))

        if previous != (self.custom_base_url, self.custom_api_key):
            # The shared LLMClient owns this account. Never leak credit state to another account/test.
            self.health.reset("custom")
            self._custom_down_models = set()
            self._custom_probe_down_models = set()
            self._custom_degraded_models = set()
            self._custom_live_models = set()
            self._custom_gateway_down_until = 0.0
            self._custom_live_updated_mono = self._custom_down_updated_mono = self._custom_probe_updated_mono = 0.0
            for key in list(self._model_cooldowns):
                if key.startswith(CUSTOM_PREFIX):
                    self._model_cooldowns.pop(key)

    def _ikhdev_status_origin(self) -> str:
        """Return public IHKDEV status site origin (`https://ikhdev.net`) ONLY when custom_base_url targets IHKDEV."""
        from urllib.parse import urlparse
        raw = str(getattr(self, "custom_base_url", "") or "").strip()
        if not raw:
            return ""
        host = (urlparse(raw).hostname or "").strip().lower()
        for root in ("ikhdev.net", "ikhdev.xyz"):
            if host == root or host.endswith("." + root):
                return f"https://{root}"
        return ""

    def custom_model_listed(self, spec: str) -> bool:
        """The fresh authenticated IHKDEV list supersedes the configured catalogue."""
        wire = spec.lower().removeprefix(CUSTOM_PREFIX)
        if (self._custom_live_updated_mono and time.monotonic() - self._custom_live_updated_mono < 300
                and self._ikhdev_status_origin()):
            return wire in self._custom_live_models
        return not self.custom_models or any(m.lower().removeprefix(CUSTOM_PREFIX) == wire for m in self.custom_models)

    async def refresh_custom_model_status(self, *, timeout: float = 5.0) -> dict[str, Any]:
        """Lightweight, zero-token, fail-open poller for custom provider model availability.

        For IHKDEV (`api.ikhdev.net`), reads:
          - `GET /v1/models` (exact live models enabled for this API key/group)
          - `GET https://ikhdev.net/api/model-down.json` (~1 KB map of currently down models)
          - `GET https://api.ikhdev.net/healthz` (38 B gateway pulse)
        Updates `_custom_live_models` & `_custom_down_models` so `_cooldown_remaining` skips down
        models in 0ms and auto-restores them on the next poll once healthy.
        """
        from . import llm as _facade

        base = str(getattr(self, "custom_base_url", "") or "").strip().rstrip("/")
        key = str(getattr(self, "custom_api_key", "") or "").strip()
        if not base or not key:
            return {"ok": False, "reason": "unconfigured"}

        from urllib.parse import urlparse
        parsed = urlparse(base)
        origin = self._ikhdev_status_origin()
        health_url = f"{parsed.scheme}://{parsed.netloc}/healthz" if (origin and parsed.scheme and parsed.netloc) else ""

        async def _get_json(url: str, headers: Optional[dict[str, str]] = None) -> tuple[int, Any]:
            try:
                r = await self._http.get(url, headers=headers or {}, timeout=timeout)
                try:
                    return r.status_code, r.json()
                except Exception:
                    return r.status_code, None
            except Exception as exc:
                return 0, str(exc)[:120]

        tasks: list[Any] = [_get_json(f"{base}/models", headers={"Authorization": f"Bearer {key}"})]
        idx_down = idx_health = idx_usage = -1
        if origin:
            idx_down = len(tasks)
            tasks.append(_get_json(f"{origin}/api/model-down.json?t={int(time.time())}", headers={"User-Agent": "slavik-bot/1.0"}))
        if health_url:
            idx_health = len(tasks)
            tasks.append(_get_json(health_url, headers={"User-Agent": "slavik-bot/1.0"}))
        if origin:
            idx_usage = len(tasks)
            tasks.append(_get_json(f"{origin}/api/usage-lite.json?t={int(time.time())}", headers={"User-Agent": "slavik-bot/1.0"}))

        generation = self._custom_generation
        results = await asyncio.gather(*tasks, return_exceptions=True)
        if generation != self._custom_generation or (base, key) != (self.custom_base_url, self.custom_api_key):
            return {"ok": False, "reason": "config_changed"}
        updated_any = False
        now_m = time.monotonic()

        def body(index: int) -> Optional[dict]:
            if index < 0 or index >= len(results):
                return None
            result = results[index]
            if isinstance(result, tuple) and result[0] == 200 and isinstance(result[1], dict):
                return result[1]
            return None

        data = (body(0) or {}).get("data")
        if isinstance(data, list) and all(
            isinstance(m, dict) and isinstance(m.get("id"), str) and m["id"].strip() for m in data
        ):
            self._custom_live_models = {m["id"].strip().lower() for m in data}
            self._custom_live_updated_mono = now_m
            # Only a fresh authenticated catalogue can lift a missing-model pause early.
            # Never clear rate limits, AUP/credit pauses or independent down probes.
            if origin:
                for spec in HELIUM_CHAIN[:2]:
                    if (spec.removeprefix(CUSTOM_PREFIX) in self._custom_live_models
                            and self._model_cooldowns.get(spec, (0, ""))[1] == "model_not_found"):
                        self._model_cooldowns.pop(spec, None)
            updated_any = True

        if idx_down >= 0:
            down = _parse_custom_down(body(idx_down), time.time())
            if down is not None:
                self._custom_down_models = down
                self._custom_down_updated_mono = now_m
                updated_any = True

        if idx_usage >= 0:
            parsed_probes = _parse_ikhdev_usage_probes(body(idx_usage), time.time())
            if parsed_probes is not None:
                p_down, p_deg = parsed_probes
                prev_pair = (self._custom_probe_down_models, self._custom_degraded_models)
                self._custom_probe_down_models = p_down
                self._custom_degraded_models = p_deg
                self._custom_probe_updated_mono = now_m
                updated_any = True
                if (p_down, p_deg) != prev_pair:
                    log.info(
                        "IHKDEV live status updated: err=%d %s | warn=%d %s",
                        len(p_down), sorted(p_down)[:8], len(p_deg), sorted(p_deg)[:8],
                    )
                    _facade.emit_event(
                        "ihkdev_status_change",
                        ok=True,
                        echo_info=False,
                        data={
                            "down": sorted(p_down)[:20],
                            "degraded": sorted(p_deg)[:20],
                            "live_count": len(self._custom_live_models),
                        },
                    )

        # 3. /healthz (IHKDEV gateway pulse)
        if idx_health >= 0 and idx_health < len(results):
            r_hz = results[idx_health]
            if isinstance(r_hz, tuple):
                code_hz, body_hz = r_hz
                if code_hz == 200 and isinstance(body_hz, dict) and str(body_hz.get("status") or "").lower() == "ok":
                    self._custom_gateway_down_until = 0.0
                    updated_any = True
                elif code_hz in (502, 503, 504):
                    self._custom_gateway_down_until = time.monotonic() + 45.0
                    log.warning("IHKDEV /healthz returned HTTP %s — pausing custom gateway for 45s", code_hz)

        if updated_any:
            self._custom_status_last_err = ""
        else:
            self._custom_status_last_err = "poll_failed"
        return {
            "ok": updated_any,
            "live_count": len(self._custom_live_models),
            "down_count": len(self._custom_down_models | self._custom_probe_down_models),
            "probe_down_count": len(self._custom_probe_down_models),
            "degraded_count": len(self._custom_degraded_models),
            "gateway_down": time.monotonic() < float(getattr(self, "_custom_gateway_down_until", 0.0) or 0.0),
        }

    async def _provider_post(self, url: str, **kwargs: Any) -> httpx.Response:
        """One half-open request for the entire custom account, including SystemOne and image APIs."""
        if url.startswith(GOOGLE_OPENAI_URL + "/"):
            auth = (kwargs.get("headers") or {}).get("Authorization")
            model = (kwargs.get("json") or {}).get("model", "")
            keys = [k.strip() for k in self.settings.google_genai_api_keys if k.strip()]
            idx = next((i for i, key in enumerate(keys) if auth == f"Bearer {key}"), -1)
            busy = self.health.google_busy
            if current_scope().get("subsystem") in ("analysis_map", "analysis_reduce"):
                _, retry = self.health.google_map_capacity(model, len(keys))
                if retry or busy.get(idx):
                    raise DecisionProviderCooldownError("google_reserve", retry_after_s=retry or 30)
            busy[idx] = busy.get(idx, 0) + 1
            try:
                response = await self._http.post(url, **kwargs)
                if response.status_code in (500, 502, 503, 504):
                    self._cool_google_key(idx, model, response.status_code)
                return response
            finally:
                busy[idx] -= 1
        if not getattr(self, "custom_base_url", "") or not url.startswith(self.custom_base_url + "/"):
            return await self._http.post(url, **kwargs)
        model = (kwargs.get("json") or kwargs.get("data") or {}).get("model", "")
        spec = CUSTOM_PREFIX + model
        if self._cooldown_remaining(spec) or not self.health.acquire("custom"):
            raise DecisionProviderCooldownError("provider_402" if self.health.remaining("custom") else "all_providers_cooled",
                                                retry_after_s=self._cooldown_remaining(spec))
        account = (self.custom_base_url, self.custom_api_key)
        req_started = time.monotonic()
        response = None
        try:
            response = await self._http.post(url, **kwargs)
            return response
        finally:
            if account == (self.custom_base_url, self.custom_api_key):
                self.health.finish("custom", response.status_code if response is not None else 0, started_at=req_started)
                if response is not None and response.status_code == 403 and model:
                    self._mark_model_cooldown(spec, 403, response.text[:400])

    async def _muse_post(self, route, url, **kwargs):
        if not self.health.acquire(route):
            raise DecisionProviderCooldownError(retry_after_s=self.health.remaining(route))
        req_started = time.monotonic()
        response = None
        try:
            response = await self._http.post(url, **kwargs)
            return response
        finally:
            self.health.finish(route, response.status_code if response is not None else 0,
                               response.text[:600] if response is not None and response.status_code >= 400 else "",
                               started_at=req_started)

    @staticmethod
    def _cooldown_key(mdl_spec: str) -> str:
        s = str(mdl_spec or "").strip().lower()
        return s[len("openrouter/"):] if s.startswith("openrouter/") else s

    def _cooldown_remaining(self, mdl_spec: str) -> float:
        from . import llm as _facade

        rem = 0.0
        now_m = time.monotonic()
        low_spec = str(mdl_spec or "").strip().lower()
        if low_spec.startswith(CUSTOM_PREFIX):
            rem = self.health.remaining("custom")
            gw_rem = float(getattr(self, "_custom_gateway_down_until", 0.0) or 0.0) - now_m
            if gw_rem > rem:
                rem = gw_rem
            wire = low_spec[len(CUSTOM_PREFIX):].strip()
            if (self._custom_down_updated_mono and now_m - self._custom_down_updated_mono < 300
                    and wire in self._custom_down_models):
                rem = max(rem, 90.0)
            if (getattr(self, "_custom_probe_updated_mono", 0.0)
                    and now_m - float(getattr(self, "_custom_probe_updated_mono", 0.0)) < 300
                    and wire in (getattr(self, "_custom_probe_down_models", None) or ())):
                rem = max(rem, 90.0)
            if low_spec in HELIUM_CHAIN and not self.custom_model_listed(low_spec):
                rem = max(rem, 90.0)
            elif (self._custom_live_updated_mono and now_m - self._custom_live_updated_mono < 300
                    and self._custom_live_models and wire != "jev-1.14"
                    and wire not in self._custom_live_models and self._ikhdev_status_origin()):
                rem = max(rem, 90.0)
        elif low_spec in ("muse-chat", MUSE_IMAGE_SPEC):
            rem = self.health.remaining(low_spec)
        elif low_spec.startswith("openrouter/"):
            or_rem = float(getattr(self, "_openrouter_402_until", 0.0) or 0.0) - now_m
            if or_rem > rem:
                rem = or_rem
        elif low_spec.startswith("opencode-go/"):
            oc_rem = max(_facade._OPENCODE_429_UNTIL, getattr(self, "_opencode_429_until", 0.0)) - now_m
            if oc_rem > rem:
                rem = oc_rem
        else:
            wire_g = low_spec.rsplit("/", 1)[-1]
            if wire_g.startswith("gemini-") and getattr(self.settings, "google_genai_api_keys", ()):
                g_rem = self.google_keys_cooldown_remaining(wire_g)
                if g_rem > rem:
                    rem = g_rem
        key = self._cooldown_key(mdl_spec)
        entry = getattr(self, "_model_cooldowns", {}).get(key)
        if not entry:
            return rem
        m_rem = float(entry[0]) - now_m
        if m_rem <= 0.0:
            self._model_cooldowns.pop(key, None)
            return rem
        return max(rem, m_rem)

    def is_opencode_go_cooled(self) -> bool:
        from . import llm as _facade

        return time.monotonic() < max(
            _facade._OPENCODE_429_UNTIL,
            float(getattr(self, "_opencode_429_until", 0.0) or 0.0),
        )

    def mark_opencode_go_429(self, body_text: str = "", *, default_sec: float = 180.0) -> float:
        from . import llm as _facade

        dur = _opencode_cooldown_duration(body_text, default_sec=default_sec)
        if body_text:
            self._opencode_limit_text = str(body_text)[:400]
        until = time.monotonic() + dur
        if until > _facade._OPENCODE_429_UNTIL:
            _facade._OPENCODE_429_UNTIL = until
        self._opencode_429_until = max(float(getattr(self, "_opencode_429_until", 0.0) or 0.0), until)
        return dur

    def clear_opencode_go_429(self) -> None:
        """Drop stale OpenCode Go limit text once a request succeeds again."""
        self._opencode_limit_text = ""

    def _mark_model_cooldown(self, mdl_spec: str, status_code: int, body_text: str = "") -> None:
        key = self._cooldown_key(mdl_spec)
        if not key:
            return
        low = str(body_text or "").lower()
        if key.startswith(("gemini-", "google/gemini-")) and status_code == 503:
            return  # Google failure belongs to the key that issued this request.
        dur = self.health.model_pause(status_code, low)
        reason = f"HTTP {status_code}"
        if key.endswith(":free") and status_code == 429:
            dur = 1800.0 if ("free-models-per-day" in low or '"x-ratelimit-remaining":"0"' in low) else 600.0
            reason = "free_429"
        elif key.endswith(":free") and status_code in (502, 503, 504):
            dur = 300.0
            reason = "free_5xx"
        elif status_code == 401 and key.startswith("opencode-go/"):
            dur = 3600.0
            self._opencode_429_until = max(
                float(getattr(self, "_opencode_429_until", 0.0) or 0.0),
                time.monotonic() + dur,
            )
            self._opencode_limit_text = str(body_text or "HTTP 401 Invalid credential")[:400]
            reason = "opencode_401_auth"
        elif status_code == 400 and ("muse-ember" in key or "muse-spark" in key):
            dur = 1800.0
            reason = "muse_400_unsupported"
        elif status_code == 402:
            if key.startswith(CUSTOM_PREFIX):
                self.health.finish("custom", 402)
                return
            dur = 3600.0
            reason = "insufficient_credits_402"
            if str(mdl_spec or "").strip().lower().startswith("openrouter/"):
                self._openrouter_402_until = max(
                    float(getattr(self, "_openrouter_402_until", 0.0) or 0.0),
                    time.monotonic() + dur,
                )
        elif status_code == 403 and ("group_denied" in low or "not available for this group" in low):
            dur = 1800.0
            reason = "group_denied_403"
        elif (status_code == 404 and key in HELIUM_CHAIN[:2]) or (
            status_code in (404, 503) and ("model_not_found" in low or "no endpoints found" in low)
        ):
            dur = 600.0
            reason = "model_not_found"
        elif status_code in (429, 503) and (
            "usage_limit_reached" in low
            or "usage limit reached" in low
            or "gousagelimiterror" in low
            or "auth_unavailable" in low
            or "rate_limit" in low
        ):
            if "gousagelimiterror" in low or ("usage limit reached" in low and "monthly" in low):
                dur = self.mark_opencode_go_429(body_text)
                reason = "opencode_monthly_limit"
            else:
                dur = 180.0
                reason = "quota_or_rate_limit"
            if key == TERRA and "usage_limit_reached" in low:
                self._quota_checks = min(4, getattr(self, "_quota_checks", 0) + 1)
                dur = min(900, 120 * 2 ** (self._quota_checks - 1))
                # The proxy sometimes embeds a JSON provider error inside its message.
                resets = re.findall(r'resets?_at[^0-9]{1,12}([0-9]{10})(?![0-9])', low)
                delays = re.findall(r'(?:resets_in_seconds|retry_after)[^0-9]{1,12}([0-9]+)', low)
                waits = [int(x)-time.time() for x in resets] + [int(x) for x in delays]
                if positive := [x for x in waits if x > 0]:
                    dur = min(positive)
        elif status_code == 403 and dur > 0.0:
            reason = "http_403_denied"
        elif status_code in (502, 503) and (key.startswith("muse/") or key == "muse-chat" or "no usable account in pool" in low):
            dur = 1800.0
            reason = "muse_unavailable"
        elif status_code in (502, 503, 504):
            dur = 45.0 if "client_timeout" in low else 120.0
            reason = "client_timeout" if "client_timeout" in low else "upstream_5xx"
        elif status_code == 429:
            dur = 60.0
            reason = "http_429"
        if dur > 0.0:
            cds = getattr(self, "_model_cooldowns", None)
            if cds is None:
                cds = self._model_cooldowns = {}
            cds[key] = (time.monotonic() + dur, reason)

    def is_custom_model_degraded(self, mdl_spec: str) -> bool:
        """True when IHKDEV live probes report this `custom/*` model in `warn`/degraded state."""
        low_spec = str(mdl_spec or "").strip().lower()
        if not low_spec.startswith(CUSTOM_PREFIX):
            return False
        upd = float(getattr(self, "_custom_probe_updated_mono", 0.0) or 0.0)
        if not upd or (time.monotonic() - upd) >= 300.0:
            return False
        wire = low_spec[len(CUSTOM_PREFIX):].strip()
        return wire in (getattr(self, "_custom_degraded_models", None) or ())

    def _order_candidates_by_cooldown(
        self,
        candidates: list[str],
        *,
        preserve_primary_on_degraded: bool = False,
    ) -> list[str]:
        if len(candidates) <= 1:
            return list(candidates)
        ready = [c for c in candidates if self._cooldown_remaining(c) <= 0.0]
        if ready:
            if candidates[0] in HELIUM_CHAIN[:2]:
                route = [m for m in HELIUM_CHAIN if m in ready]
                rest = [m for m in ready if m not in route]
                return route + sorted(rest, key=self.is_custom_model_degraded)
            if preserve_primary_on_degraded and ready[0] == candidates[0]:
                head = [ready[0]]
                rest = ready[1:]
                return head + [c for c in rest if not self.is_custom_model_degraded(c)] + [
                    c for c in rest if self.is_custom_model_degraded(c)
                ]
            healthy = [c for c in ready if not self.is_custom_model_degraded(c)]
            degraded = [c for c in ready if self.is_custom_model_degraded(c)]
            return healthy + degraded
        return sorted(candidates, key=lambda c: self._cooldown_remaining(c))

    def effective_dialogue_route(self, primary: str = "") -> str:
        """Predict which dialogue model will actually run right now given active cooldowns."""
        prim = (primary or self.settings.default_chat_model or TERRA).strip()
        has_custom = bool(self.custom_base_url and self.custom_api_key)
        nsfw_active = bool(current_ihkdev_safety_scope().get("allow_nsfw", False))
        if prim in (TERRA, "custom/gpt-6.1-terra", FLASH):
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
        else:
            pool = FALLBACK_CHAT_MODELS
        if has_custom and prim in HELIUM_CHAIN[:2]:
            pool = (*HELIUM_CHAIN[HELIUM_CHAIN.index(prim) + 1:], *pool)
        cands = [prim] + [m for m in pool if m != prim]
        if nsfw_active:
            cands = [m for m in cands if not is_ihkdev_strict_model(m)]
            if is_ihkdev_strict_model(prim):
                _insert_substitutes(cands, 0, self._ihkdev_safe_substitutes(prim, allow_nsfw=True))
        ordered = self._order_candidates_by_cooldown(cands, preserve_primary_on_degraded=True)
        return ordered[0] if ordered else prim

    def _ihkdev_safe_substitutes(
        self,
        model_spec: str,
        *,
        allow_nsfw: bool = False,
        needs_vision: bool = False,
        is_image_gen: bool = False,
    ) -> list[str]:
        has_cliproxy = bool(self.settings.cliproxy_api_key)
        has_google = bool(self.settings.google_genai_api_keys)
        configured = self.custom_models_raw
        if not configured.strip() and self._custom_live_updated_mono and time.monotonic() - self._custom_live_updated_mono < 300:
            configured = ",".join(self._custom_live_models)
        options = ihkdev_permissive_substitutes(
            model_spec,
            has_muse=bool(self.settings.muse_image_api_key),
            has_openrouter=bool(self.settings.openrouter_api_key),
            allow_nsfw=allow_nsfw,
            needs_vision=needs_vision,
            is_image_gen=is_image_gen,
            has_cliproxy=has_cliproxy,
            has_google=has_google,
            custom_models=configured,
        )
        return [m for m in options if self._cooldown_remaining(m) <= 0]

    def get_route_health(self) -> dict[str, Any]:
        """Expose live cooldowns and predicted active dialogue route for Web Panel /api/status & /api/health."""
        now = time.monotonic()
        cooldowns: dict[str, dict[str, Any]] = {}
        for mdl, (until, reason) in list((getattr(self, "_model_cooldowns", None) or {}).items()):
            rem = max(0.0, float(until) - now)
            if rem > 0.0:
                cooldowns[str(mdl)] = {"retry_after_s": round(rem, 1), "reason": str(reason)}
        st_upd = max(self._custom_live_updated_mono, self._custom_down_updated_mono, getattr(self, "_custom_probe_updated_mono", 0.0))
        all_down = (getattr(self, "_custom_down_models", None) or set()) | (getattr(self, "_custom_probe_down_models", None) or set())
        all_deg = getattr(self, "_custom_degraded_models", None) or set()
        custom_status = {
            "live_count": len(getattr(self, "_custom_live_models", None) or ()),
            "down_count": len(all_down),
            "down_sample": sorted(all_down)[:16],
            "degraded_count": len(all_deg),
            "degraded_sample": sorted(all_deg)[:12],
            "live_age_s": round(now - self._custom_live_updated_mono, 1) if self._custom_live_updated_mono else None,
            "down_age_s": round(now - self._custom_down_updated_mono, 1) if self._custom_down_updated_mono else None,
            "probe_age_s": round(now - self._custom_probe_updated_mono, 1) if getattr(self, "_custom_probe_updated_mono", 0.0) else None,
            "age_s": round(max(0.0, now - st_upd), 1) if st_upd > 0.0 else None,
            "gateway_down": now < float(getattr(self, "_custom_gateway_down_until", 0.0) or 0.0),
        }
        return {
            "default_chat_model": self.settings.default_chat_model,
            "effective_dialogue_route": self.effective_dialogue_route(self.settings.default_chat_model),
            "terra_quota_checks": int(getattr(self, "_quota_checks", 0) or 0),
            "cooldowns": cooldowns,
            "custom_status": custom_status,
        }

    def set_helper_callback(self, cb: Optional[Any]) -> None:
        """Attach a sync callback `(name, ok, detail)` told when a helper model answers or fails."""
        self._helper_cb = cb

    def _note_helper(self, name: str, ok: bool, detail: str = "") -> None:
        cb = getattr(self, "_helper_cb", None)
        if cb is None:
            return
        if ok and name in ("director", "initiative", "embeddings"):
            self.clear_opencode_go_429()
        fallback_detail = (
            getattr(self, "_opencode_limit_text", "")
            if (not ok and name in ("director", "initiative", "embeddings") and self.is_opencode_go_cooled())
            else ""
        )
        try:
            cb(name, ok, detail or fallback_detail)
        except Exception as e:
            log.debug("Helper state callback failed: %s", e)

    def set_usage_callback(self, cb: Optional[Any]) -> None:
        """Attach an async/sync callback receiving per-API-call token & latency records."""
        self._usage_cb = cb

    def _dispatch_usage(
        self,
        *,
        subsystem: str,
        model: str,
        operation: str = "",
        error_kind: str = "",
        http_status: Optional[int] = None,
        input_tokens: int = 0,
        cached_tokens: int = 0,
        output_tokens: int = 0,
        reasoning_tokens: int = 0,
        images_count: int = 0,
        latency_ms: int = 0,
        ok: bool = True,
        error: str = "",
    ) -> None:
        cb = self._usage_cb
        if cb is None:
            return
        sc = current_scope()
        rec = {
            "subsystem": sc.get("subsystem") or subsystem,
            "operation": operation or sc.get("subsystem") or subsystem,
            "error_kind": error_kind,
            "http_status": http_status,
            "model": str(model or ""),
            "chat_id": int(sc.get("chat_id") or 0),
            "user_id": int(sc.get("user_id") or 0),
            "turn_id": str(sc.get("turn_id") or ""),
            "input_tokens": max(0, int(input_tokens or 0)),
            "cached_tokens": max(0, int(cached_tokens or 0)),
            "output_tokens": max(0, int(output_tokens or 0)),
            "reasoning_tokens": max(0, int(reasoning_tokens or 0)),
            "images_count": max(0, int(images_count or 0)),
            "latency_ms": max(0, int(latency_ms or 0)),
            "ok": bool(ok),
            "error": str(error or "")[:240],
        }
        try:
            res = cb(rec)
            if asyncio.iscoroutine(res):
                try:
                    loop = asyncio.get_running_loop()
                    t = loop.create_task(res)
                    t.add_done_callback(lambda fut: fut.exception() if not fut.cancelled() else None)
                except RuntimeError:
                    res.close()
        except Exception:
            pass

    async def close(self) -> None:
        await self._http.aclose()

    def _cliproxy_headers(self, session_key: str = "") -> dict[str, str]:
        h = {"Content-Type": "application/json"}
        if session_key:
            h["x-session-id"] = _cliproxy_session_id(session_key)
        if self.settings.cliproxy_api_key:
            h["Authorization"] = f"Bearer {self.settings.cliproxy_api_key}"
        return h

    def _opencode_headers(self, session_key: str = "") -> dict[str, str]:
        sid = self._default_opencode_session
        if session_key:
            sid = "ses_slavik_" + hashlib.sha256(session_key.encode()).hexdigest()[:16]
        h = {
            "Content-Type": "application/json",
            "x-opencode-session": sid,
        }
        if self.settings.opencode_go_api_key:
            h["Authorization"] = f"Bearer {self.settings.opencode_go_api_key}"
        return h

    def _openrouter_headers(self) -> dict[str, str]:
        h = {
            "Content-Type": "application/json",
            "X-Title": "slavik-bot",
        }
        if self.settings.openrouter_api_key:
            h["Authorization"] = f"Bearer {self.settings.openrouter_api_key}"
        return h

    def _custom_headers(self) -> dict[str, str]:
        h = {"Content-Type": "application/json"}
        if self.custom_api_key:
            h["Authorization"] = f"Bearer {self.custom_api_key}"
        return h

    def _pick_google_key(self, wire_model: str = "", *, purpose: str = "") -> tuple[int, dict[str, str]]:
        """Pick the next non-cooled official Google API key for `wire_model` (enforcing free-key ceiling)."""
        if wire_model and not is_allowed_on_free_google_keys(wire_model, purpose=purpose):
            log.warning(
                "Google free-key ceiling blocked %s (purpose=%s); keep heavy Gemini models on custom/*.",
                wire_model, purpose or "chat",
            )
            return -1, {}
        keys = tuple(str(k).strip() for k in (self.settings.google_genai_api_keys or ()) if str(k).strip())
        if not keys:
            return -1, {"Content-Type": "application/json"}
        cds: dict[tuple[int, str], float] = self.health.google_keys
        self._google_key_cooldowns = cds
        now = time.monotonic()
        n = len(keys)
        start = (getattr(self, "_google_key_turn", -1) + 1) % n
        indices = [(start + off) % n for off in range(n)]
        for idx in sorted(indices, key=lambda i: self.health.google_busy.get(i, 0)):
            if float(cds.get((idx, wire_model), 0.0) or 0.0) <= now:
                chosen = idx
                break
        else:
            return -1, {}
        self._google_key_turn = chosen
        return chosen, {"Content-Type": "application/json", "Authorization": f"Bearer {keys[chosen]}"}

    def _cool_google_key(self, key_idx: int, wire_model: str, status_code: int, body_text: str = "") -> None:
        if key_idx < 0:
            return
        cds: dict[tuple[int, str], float] = self.health.google_keys
        self._google_key_cooldowns = cds
        low = str(body_text or "").lower()
        if status_code == 404:
            dur = 86400.0
        elif status_code in (401, 403):
            dur = 3600.0
        elif status_code == 402:
            dur = 21600.0
        elif status_code == 429:
            is_daily = any(
                tok in low
                for tok in (
                    "perday", "per_day", "daily", "requests_per_day",
                    "quota exceeded for metric", "free_tier_requests",
                )
            )
            is_per_minute = any(
                tok in low for tok in ("per_minute", "perminute", "requestsperminute", "rpm")
            )
            dur = 1800.0 if is_daily else (70.0 if is_per_minute else 12.0)
        elif status_code in (500, 502, 503, 504):
            dur = 120.0
        else:
            dur = 120.0
        prev_until = float(cds.get((key_idx, wire_model), 0.0) or 0.0)
        cds[(key_idx, wire_model)] = max(prev_until, time.monotonic() + dur)

    def _resolve_endpoint(self, model_spec: str, session_key: str = "") -> tuple[str, dict[str, str], str]:
        if model_spec.startswith(CUSTOM_PREFIX) and self.custom_base_url:
            return (self.custom_base_url, self._custom_headers(), model_spec[len(CUSTOM_PREFIX):])
        if model_spec.startswith("openrouter/") and self.settings.openrouter_api_key:
            return (
                self.settings.openrouter_base_url,
                self._openrouter_headers(),
                model_spec.split("/", 1)[1],
            )
        if model_spec.startswith("opencode-go/") and self.settings.opencode_go_api_key:
            wire = model_spec.split("/", 1)[1]
            wire = _DEPRECATED_OPENCODE_MODEL_MAP.get(wire, wire)
            return (
                self.settings.opencode_go_base_url,
                self._opencode_headers(session_key),
                wire,
            )
        wire = model_spec.rsplit("/", 1)[-1]
        if wire.lower().startswith("gemini-"):
            _, headers = self._pick_google_key(wire)
            return GOOGLE_OPENAI_URL, headers, wire
        return (
            self.settings.cliproxy_base_url,
            self._cliproxy_headers(session_key=session_key),
            model_spec,
        )

    def google_keys_cooldown_remaining(self, wire_model: str) -> float:
        """Return 0.0 if at least one Google GenAI key is ready for `wire_model`, else shortest remaining cooldown (s)."""
        keys = tuple(str(k).strip() for k in (self.settings.google_genai_api_keys or ()) if str(k).strip())
        if not keys:
            return 0.0
        cds: dict[tuple[int, str], float] = getattr(self, "_google_key_cooldowns", None) or {}
        now = time.monotonic()
        rems = [float(cds.get((idx, wire_model), 0.0) or 0.0) - now for idx in range(len(keys))]
        if any(r <= 0.0 for r in rems):
            return 0.0
        return max(0.0, min(rems))

    def has_google_keys_for(self, wire_model: str) -> bool:
        keys = tuple(str(k).strip() for k in (self.settings.google_genai_api_keys or ()) if str(k).strip())
        if not keys:
            return False
        return self.google_keys_cooldown_remaining(wire_model) <= 0.0

    def has_custom_systemone(self) -> bool:
        if not (self.custom_base_url and self.custom_api_key):
            return False
        # jev-1.14 lives on /systemone (not /chat/completions), so it is not listed in chat CUSTOM_LLM_MODELS;
        # unsupported custom gateways get auto-cooled on first 404/400 in _call_custom_systemone.
        return self._cooldown_remaining(f"{CUSTOM_PREFIX}jev-1.14") <= 0.0
