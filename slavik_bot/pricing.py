"""Model pricing/cost estimator and Turn Irrationality/Efficiency detector (v8.8).

Pure, zero-IO utilities shared by LLMClient metering, Turn tracing, Benchmark
snapshots, Admin Panel cost charts, and the Antigravity AI Reviewer pipeline.
"""
from __future__ import annotations

import json
import re
from typing import Any, Optional

DEFAULT_USD_TO_RUB = 95.0

# Prices in USD per 1,000,000 tokens (in / cached_in / out) and per_image for art models.
# Editable at runtime via DB setting `pricing_config_json` in the Admin Panel.
DEFAULT_MODEL_PRICING: dict[str, dict[str, float]] = {
    # IHKDEV (USD per million tokens)
    "custom/qwen3.8-max-0902": {"in": 0.015, "out": 0.06},
    "custom/deepseek-v4.1-flash-1214": {"in": 0.05, "out": 0.20},
    "custom/deepseek-v4.1-flash-1017": {"in": 0.05, "out": 0.20},
    "custom/kimi-k3.1-pro": {"in": 0.3125, "out": 3.125},
    "custom/deepseek-v4.1-flash-1214-uncensored": {"in": 0.10, "out": 0.36},
    "custom/gemini-4-helium": {"in": 0.10, "cached_in": 0.025, "out": 0.40},
    # OpenCode Go primary chat & aux models
    "opencode-go/deepseek-v4.1-flash": {"in": 0.27, "cached_in": 0.07, "out": 1.10},
    "opencode-go/deepseek-v4.1-flash-fast": {"in": 0.27, "cached_in": 0.07, "out": 1.10},
    "opencode-go/glm-5.3-flash": {"in": 0.15, "cached_in": 0.04, "out": 0.60},
    "opencode-go/qwen4-max": {"in": 0.40, "cached_in": 0.10, "out": 1.60},
    "opencode-go/mimo-v2.6-flash": {"in": 0.10, "cached_in": 0.025, "out": 0.40},
    # SystemOne Decision, Long-Read & Embeddings
    "opencode-go/subq-savant-1.5": {"in": 0.10, "cached_in": 0.01, "out": 0.50},
    "opencode-go/subq-savant-1.4-free": {"in": 0.0, "cached_in": 0.0, "out": 0.0},
    "opencode-go/gemini-decision-1": {"in": 0.075, "cached_in": 0.02, "out": 0.30},
    "opencode-go/gemini-decision-2": {"in": 0.075, "cached_in": 0.02, "out": 0.30},
    "gemini-decision-1": {"in": 0.075, "cached_in": 0.02, "out": 0.30},
    "gemini-decision-2": {"in": 0.075, "cached_in": 0.02, "out": 0.30},
    "opencode-go/gpt-6-luna-decision": {"in": 0.10, "cached_in": 0.025, "out": 0.40},
    "gpt-6-luna-decision": {"in": 0.10, "cached_in": 0.025, "out": 0.40},
    "opencode-go/gemini-embedding-2": {"in": 0.02, "cached_in": 0.02, "out": 0.0},
    "gemini-embedding-2": {"in": 0.02, "cached_in": 0.02, "out": 0.0},
    # Direct official Google GenAI Free Tier key pool (`GOOGLE_GENAI_API_KEYS`)
    "google/gemini-decision-2": {"in": 0.0, "cached_in": 0.0, "out": 0.0},
    "google/gemini-decision-1": {"in": 0.0, "cached_in": 0.0, "out": 0.0},
    "google/gemini-embedding-2": {"in": 0.0, "cached_in": 0.0, "out": 0.0},
    "google/gemini-embedding-2-preview": {"in": 0.0, "cached_in": 0.0, "out": 0.0},
    "google-direct/gemini-3.5-flash-lite": {"in": 0.0, "cached_in": 0.0, "out": 0.0},
    "google-direct/gemini-3-flash-preview": {"in": 0.0, "cached_in": 0.0, "out": 0.0},
    "google-direct/gemini-2.5-flash": {"in": 0.0, "cached_in": 0.0, "out": 0.0},
    "google-direct/gemini-2.5-flash-lite": {"in": 0.0, "cached_in": 0.0, "out": 0.0},
    "google/gemini-3.8-flash-tts": {"in": 0.0, "cached_in": 0.0, "out": 0.0},
    "google/gemini-3.8-flash-lite-tts": {"in": 0.0, "cached_in": 0.0, "out": 0.0},
    "google/gemini-3.1-flash-tts-preview": {"in": 0.0, "cached_in": 0.0, "out": 0.0},
    "google/gemini-2.5-flash-preview-tts": {"in": 0.0, "cached_in": 0.0, "out": 0.0},
    # Proxy / Frontier Gemini / GPT / Claude / Grok models
    "gemini-4-neon": {"in": 3.00, "cached_in": 0.75, "out": 15.00},
    "gemini-4-hydrogen": {"in": 1.25, "cached_in": 0.31, "out": 5.00},
    "gemini-4-carbon": {"in": 4.00, "cached_in": 1.00, "out": 20.00},
    "gemini-3.5-flash-lite": {"in": 0.0, "cached_in": 0.0, "out": 0.0},
    "gemini-2.5-flash": {"in": 0.15, "cached_in": 0.04, "out": 0.60},
    "gemini-2.5-pro": {"in": 1.25, "cached_in": 0.31, "out": 10.00},
    "gpt-6.3-astra": {"in": 2.00, "cached_in": 0.50, "out": 16.00},
    "gpt-6.2-sol": {"in": 1.75, "cached_in": 0.44, "out": 14.00},
    "gpt-6.1-terra": {"in": 1.25, "cached_in": 0.31, "out": 10.00},
    "gpt-5.6-terra": {"in": 1.25, "cached_in": 0.31, "out": 10.00},
    "gpt-5.6-sol": {"in": 1.25, "cached_in": 0.31, "out": 10.00},
    "gpt-6-luna": {"in": 0.25, "cached_in": 0.06, "out": 2.00},
    # Image generation models (per_image in USD)
    "gemini-3-pro-image-preview": {"in": 0.50, "cached_in": 0.12, "out": 2.00, "per_image": 0.04},
    "gemini-2.5-flash-image": {"in": 0.30, "cached_in": 0.08, "out": 1.20, "per_image": 0.03},
    "gpt-image-1": {"in": 0.50, "cached_in": 0.12, "out": 2.00, "per_image": 0.04},
    "gpt-image-2.6": {"in": 0.50, "cached_in": 0.12, "out": 2.00, "per_image": 0.04},
    "gpt-image-2.6-flare": {"in": 0.30, "cached_in": 0.08, "out": 1.20, "per_image": 0.03},
    "custom/gpt-image-2.6-flare": {"in": 0.30, "cached_in": 0.08, "out": 1.20, "per_image": 0.03},
    "custom/gpt-image-2": {"in": 0.40, "cached_in": 0.10, "out": 1.60, "per_image": 0.04},
    # OpenCode Go native multimodal video+image+PDF understanding (Muse Ember 1.1, successor to muse-spark-1.3-contributor)
    "opencode-go/muse-ember-1.1": {"in": 0.0, "cached_in": 0.0, "out": 0.0},
    "opencode-go/muse-spark-1.3-contributor": {"in": 0.0, "cached_in": 0.0, "out": 0.0},
    # OpenRouter native multimodal video+audio+OCR understanding (Meta Muse Ember 1.1)
    "openrouter/meta/muse-ember-1.1:free": {"in": 0.0, "cached_in": 0.0, "out": 0.0},
    "meta/muse-ember-1.1:free": {"in": 0.0, "cached_in": 0.0, "out": 0.0},
    "openrouter/meta/muse-ember-1.1": {"in": 0.07, "cached_in": 0.002, "out": 0.35},
    "meta/muse-ember-1.1": {"in": 0.07, "cached_in": 0.002, "out": 0.35},
    "openrouter/meta/muse-ember": {"in": 0.10, "cached_in": 0.004, "out": 0.50},
    "meta/muse-ember": {"in": 0.10, "cached_in": 0.004, "out": 0.50},
    # NanoGPT music generation, cover & edit models (flat / typical per-generation pricing)
    "nanogpt/google/lyria-4": {"in": 0.0, "cached_in": 0.0, "out": 0.0, "per_request": 0.11},
    "nanogpt/google/lyria-3.5": {"in": 0.0, "cached_in": 0.0, "out": 0.0, "per_request": 0.11},
    "nanogpt/google/lyria-3-pro/music": {"in": 0.0, "cached_in": 0.0, "out": 0.0, "per_request": 0.08},
    "nanogpt/ACE-Step-v1.5-XL-Turbo": {"in": 0.0, "cached_in": 0.0, "out": 0.0, "per_request": 0.005},
    "nanogpt/yue2-3b/music-to-music": {"in": 0.0, "cached_in": 0.0, "out": 0.0, "per_request": 0.15},
    "nanogpt/minimax/music-cover": {"in": 0.0, "cached_in": 0.0, "out": 0.0, "per_request": 0.15},
    "nanogpt/minimax/music-3": {"in": 0.0, "cached_in": 0.0, "out": 0.0, "per_request": 0.15},
    # OpenRouter Google Lyria music generation & editing (flat per-song/edit request pricing)
    "openrouter/google/lyria-4": {"in": 0.0, "cached_in": 0.0, "out": 0.0, "per_request": 0.10},
    "google/lyria-4": {"in": 0.0, "cached_in": 0.0, "out": 0.0, "per_request": 0.10},
    "openrouter/google/lyria-3.5": {"in": 0.0, "cached_in": 0.0, "out": 0.0, "per_request": 0.08},
    "google/lyria-3.5": {"in": 0.0, "cached_in": 0.0, "out": 0.0, "per_request": 0.08},
    "openrouter/google/lyria-3-pro-preview": {"in": 0.0, "cached_in": 0.0, "out": 0.0, "per_request": 0.08},
    "google/lyria-3-pro-preview": {"in": 0.0, "cached_in": 0.0, "out": 0.0, "per_request": 0.08},
    "openrouter/google/lyria-3-clip-preview": {"in": 0.0, "cached_in": 0.0, "out": 0.0, "per_request": 0.04},
    "google/lyria-3-clip-preview": {"in": 0.0, "cached_in": 0.0, "out": 0.0, "per_request": 0.04},
    # OpenRouter ScaleDown Classify-1 (uncensored Decisions API for NSFW chats & censorship fallback)
    "openrouter/scaledown/classify-1": {"in": 0.04, "cached_in": 0.04, "out": 0.0},
    "scaledown/classify-1": {"in": 0.04, "cached_in": 0.04, "out": 0.0},
    # Legacy OpenRouter stealth video model (retired 404, kept for historical trace billing)
    "openrouter/stealth/tinsel-alpha": {"in": 0.0, "cached_in": 0.0, "out": 0.0},
    "stealth/tinsel-alpha": {"in": 0.0, "cached_in": 0.0, "out": 0.0},
    # Fallback default
    "_default": {"in": 0.30, "cached_in": 0.08, "out": 1.20, "per_image": 0.035},
}


def merge_pricing_config(raw_override: Optional[str | dict[str, Any]] = None) -> dict[str, Any]:
    """Build effective pricing config merging DEFAULT_MODEL_PRICING with optional DB override."""
    usd_to_rub = DEFAULT_USD_TO_RUB
    models: dict[str, dict[str, float]] = {k: dict(v) for k, v in DEFAULT_MODEL_PRICING.items()}
    obj: dict[str, Any] = {}
    if isinstance(raw_override, dict):
        obj = raw_override
    elif isinstance(raw_override, str) and raw_override.strip():
        try:
            parsed = json.loads(raw_override)
            if isinstance(parsed, dict):
                obj = parsed
        except Exception:
            obj = {}
    if obj:
        try:
            r = float(obj.get("usd_to_rub") or 0)
            if 10.0 <= r <= 500.0:
                usd_to_rub = r
        except (TypeError, ValueError):
            pass
        custom_m = obj.get("models")
        if isinstance(custom_m, dict):
            for mk, mv in custom_m.items():
                if not isinstance(mv, dict):
                    continue
                clean_entry: dict[str, float] = {}
                for fk in ("in", "cached_in", "out", "per_image", "per_request"):
                    if fk in mv and mv[fk] is not None:
                        try:
                            clean_entry[fk] = max(0.0, float(mv[fk]))
                        except (TypeError, ValueError):
                            pass
                if clean_entry:
                    base = dict(models.get(str(mk), models["_default"]))
                    base.update(clean_entry)
                    models[str(mk)] = base
    return {"usd_to_rub": usd_to_rub, "models": models}


def _lookup_model_rate(model: str, models: dict[str, dict[str, float]]) -> dict[str, float]:
    m = (model or "").strip()
    if not m:
        return models.get("_default", DEFAULT_MODEL_PRICING["_default"])
    if m in models:
        return models[m]
    ml = m.lower()
    stripped = ml.split("/", 1)[-1]
    for k, v in models.items():
        if k == "_default":
            continue
        kl = k.lower()
        if kl == ml or kl.split("/", 1)[-1] == stripped:
            return v
    # Substring family match (longest key wins)
    best_k = ""
    best_v: Optional[dict[str, float]] = None
    for k, v in models.items():
        if k == "_default":
            continue
        base_k = k.lower().split("/", 1)[-1]
        if base_k and (base_k in stripped or stripped in base_k) and len(base_k) > len(best_k):
            best_k = base_k
            best_v = v
    if best_v is not None:
        return best_v
    if "embed" in ml:
        return {"in": 0.02, "cached_in": 0.02, "out": 0.0}
    if "decision" in ml or "lite" in ml or "nano" in ml:
        return {"in": 0.08, "cached_in": 0.02, "out": 0.30}
    if "image" in ml or "flux" in ml:
        return {"in": 0.40, "cached_in": 0.10, "out": 1.60, "per_image": 0.04}
    if "flash" in ml or "mini" in ml or "luna" in ml:
        return {"in": 0.25, "cached_in": 0.06, "out": 1.00}
    if "pro" in ml or "max" in ml or "sol" in ml or "neon" in ml or "carbon" in ml:
        return {"in": 2.00, "cached_in": 0.50, "out": 10.00}
    return models.get("_default", DEFAULT_MODEL_PRICING["_default"])


def estimate_usage_cost(
    *,
    model: str,
    input_tokens: int = 0,
    cached_tokens: int = 0,
    output_tokens: int = 0,
    images: int = 0,
    pricing_cfg: Optional[dict[str, Any]] = None,
) -> tuple[float, float]:
    """Return (cost_usd, cost_rub) rounded to 6 / 4 decimals."""
    cfg = pricing_cfg if isinstance(pricing_cfg, dict) and "models" in pricing_cfg else merge_pricing_config(None)
    rate = _lookup_model_rate(model, cfg["models"])
    usd_to_rub = float(cfg.get("usd_to_rub") or DEFAULT_USD_TO_RUB)

    in_tot = max(0, int(input_tokens or 0))
    cat = max(0, min(in_tot, int(cached_tokens or 0)))
    uncached_in = max(0, in_tot - cat)
    out_tot = max(0, int(output_tokens or 0))
    img_n = max(0, int(images or 0))

    cost_usd = (
        (uncached_in / 1_000_000.0) * float(rate.get("in", 0.30))
        + (cat / 1_000_000.0) * float(rate.get("cached_in", rate.get("in", 0.30) * 0.25))
        + (out_tot / 1_000_000.0) * float(rate.get("out", 1.20))
        + img_n * float(rate.get("per_image", 0.035))
        + float(rate.get("per_request", 0.0))
    )
    cost_usd = round(cost_usd, 6)
    cost_rub = round(cost_usd * usd_to_rub, 4)
    return cost_usd, cost_rub


def infer_subsystem_from_session(session_key: str, default: str = "main_llm") -> str:
    sk = (session_key or "").strip().lower()
    if not sk:
        return default
    if sk.startswith(("analysis:", "analysis_map:")):
        return "analysis_map"
    if sk.startswith("analysis_reduce:"):
        return "analysis_reduce"
    if sk.startswith(("bg_task_", "background_task", "finalize_background")):
        return "background_task"
    if sk.startswith("chat_digest"):
        return "chat_digest"
    if sk.startswith("emotion_v35"):
        return "emotion_v35"
    if sk.startswith("lore_router"):
        return "lore_router"
    if sk.startswith("advisor_world"):
        return "advisor_world"
    if sk.startswith("advisor_intent"):
        return "advisor_intent"
    if sk.startswith("advisor_theory"):
        return "advisor_theory"
    if sk.startswith("creative_consult"):
        return "creative_consult"
    if sk.startswith("chat_"):
        return "main_llm"
    if "vision" in sk:
        return "vision"
    if "audio" in sk or "stt" in sk:
        return "audio"
    if "image_safety" in sk or "safety" in sk or "ihkdev_aup" in sk:
        return "image_safety"
    if "scout" in sk or "search_fallback" in sk:
        return "chunk_scout"
    if "style_coach" in sk or sk.startswith("style_post"):
        return "style_coach"
    if "decision" in sk or "context_ai" in sk:
        return "decision_1"
    if "embed" in sk:
        return "embeddings"
    if any(
        k in sk
        for k in (
            "mem", "reflect", "compress", "portrait", "s2", "consolidat",
            "summary", "profile", "user_facts", "pulse_", "bg_observer", "afterthought", "dream_",
        )
    ):
        return "memory_s2"
    if "art" in sk or "image" in sk or "sticker" in sk:
        return "art"
    if "tts" in sk or "voice" in sk:
        return "tts"
    if "skill" in sk:
        return "skills"
    return default


def normalize_tool_signature(tool_name: str, args: Any) -> str:
    """Stable normalized key for detecting duplicate tool calls inside a single turn."""
    fn = str(tool_name or "").strip().lower()
    if isinstance(args, dict):
        try:
            norm = json.dumps(args, ensure_ascii=False, sort_keys=True, default=str)
        except Exception:
            norm = repr(args)
    else:
        norm = str(args or "").strip()
    norm = re.sub(r"\s+", " ", norm).strip().lower()
    return f"{fn}:{norm[:300]}"


_HEAVY_LATENCY_TOOLS = frozenset({
    "python_repl", "generate_art", "generate_music", "generate_sticker_set", "web_crawl",
    "web_map", "search_chat_history", "send_voice", "find_character_ref",
    "find_chat_references", "video_to_meme", "get_chat_digest",
    "video_director", "toster_archive", "inspect_video", "web_extract",
    "web_search", "chat_search", "web_image_search", "chat_analytics",
    "chat_sql", "browser", "reverse_image_search",
})
_BATCHABLE_TOOLS = frozenset({
    "chat_inspect_image", "web_inspect_image", "web_image_search", "web_search",
    "chat_read_context", "fetch_url", "memory_open",
})


_IMPOSSIBLE_CYR_RE = re.compile(r"(?:[ьъ][ыъ]|[аеёиоуыэюя]{4,}|[бвгджзклмнпрстфхцчшщ]{6,}|[а-яё]{24,})", re.I)


def _has_glued_bpe_tail(text: str) -> bool:
    """Telemetry-only detector for unmistakable BPE token glitches (no text mutation)."""
    if not text or "http" in text or "```" in text:
        return False
    from .typos import is_bpe_latin_eos_glitch
    words = re.findall(r"[A-Za-zА-Яа-яЁё]+", text)
    if words and is_bpe_latin_eos_glitch(words[-1]):
        return True
    return any(_IMPOSSIBLE_CYR_RE.search(w) for w in words)


def evaluate_turn_anomalies(
    *,
    prompt_tokens: int,
    cached_tokens: int,
    completion_tokens: int,
    reasoning_tokens: int = 0,
    total_ms: int = 0,
    llm_ms: int = 0,
    tools_ms: int = 0,
    recall_ms: int = 0,
    llm_rounds: int = 1,
    tool_calls_count: int = 0,
    tool_errors_count: int = 0,
    duplicate_tool_calls: int = 0,
    tool_names: Optional[list[str]] = None,
    grounding_retries: int = 0,
    unlinked_broken: int = 0,
    trigger_kind: str = "direct",
    suppressed_reason: str = "",
    final_text_len: int = 0,
    sent_media_or_voice: bool = False,
    tool_steps: list[dict[str, Any]] | None = None,
    error: str = "",
    final_text: str = "",
    ttfr_ms: int = 0,
    queue_wait_ms: int = 0,
    trigger_text_len: int = 0,
) -> tuple[list[str], int, dict[str, Any]]:
    """Detect both hard failures AND silent irrationality/waste on zero-error turns.

    Returns `(flags, anomaly_score_0_100, efficiency_metrics)`.
    A turn with `anomaly_score >= 20` is surfaced for Antigravity qualitative review.
    """
    flags: list[str] = []
    score = 0
    tnames = [str(x) for x in (tool_names or ()) if x]
    pt = max(0, int(prompt_tokens or 0))
    cat = max(0, min(pt, int(cached_tokens or 0)))
    ct = max(0, int(completion_tokens or 0))
    rt = max(0, int(reasoning_tokens or 0))
    tot_tok = pt + ct
    cache_pct = round(100.0 * cat / pt, 1) if pt > 0 else 0.0
    rounds = max(0, int(llm_rounds or 0))
    tcalls = max(0, int(tool_calls_count or 0))
    terrs = max(0, int(tool_errors_count or 0))
    dups = max(0, int(duplicate_tool_calls or 0))
    wall = max(0, int(total_ms or 0))
    has_heavy_tool = any(t in _HEAVY_LATENCY_TOOLS for t in tnames)

    if (error or "").strip():
        flags.append("error")
        score += 35

    if terrs > 0:
        flags.append("tool_error")
        score += 15 if terrs == 1 else 25

    if dups > 0:
        flags.append("duplicate_tool_call")
        score += min(35, 22 + (dups - 1) * 8)

    from collections import Counter as _Counter
    _bt_counts = _Counter(t for t in tnames if t in _BATCHABLE_TOOLS)
    if tool_steps is not None:
        rounds_seen = set()
        for st in tool_steps:
            name = st.get("tool")
            args = st.get("args_obj") or {}
            if name in _BATCHABLE_TOOLS and not any(isinstance(v, list) and len(v) > 1 for v in args.values()):
                rounds_seen.add((name, st.get("step")))
        _bt_counts = _Counter(name for name, _ in rounds_seen)
    _unbatched_extra = sum(cnt - 1 for cnt in _bt_counts.values() if cnt >= 3)
    if _unbatched_extra > 0:
        flags.append("unbatched_serial_calls")
        score += min(20, 8 + _unbatched_extra * 3)
    batching_eff_pct = round(100.0 * max(0, tcalls - _unbatched_extra) / max(1, tcalls), 1) if tcalls > 0 else 100.0

    if rounds >= 4 or tcalls >= 5:
        flags.append("high_steps")
        score += 15 if (rounds < 6 and tcalls < 8) else 25

    # Weight cached prompt tokens at 12% (reflecting ~10x prompt-cache discount) so normal cached turns
    # with a ~20k static system/history prefix do NOT drown real anomalies in false token_burn noise.
    uncached_in = max(0, pt - cat)
    eff_tok = uncached_in + int(cat * 0.12) + ct
    # A cold cache on the first round is the price of starting, not waste: one round's prompt is not counted as burn
    # (20.12 review: 45 of 69 "suspicious" turns were just a cold start or one ordinary tool call).
    cold_start = min(uncached_in, pt // max(1, rounds))
    burn_tok = eff_tok - cold_start
    has_async_art = bool(set(tnames) & {"generate_art", "generate_sticker_set"})
    has_sticker_send = "send_sticker" in tnames
    has_delivered_artifact = bool(
        sent_media_or_voice
        or has_async_art
        or has_sticker_send
        or (set(tnames) & {"send_dm", "forward_messages"})
    )
    if (
        burn_tok >= 25_000
        or tot_tok >= 400_000
        or (
            burn_tok >= 15_000
            and final_text_len < 240
            and not has_delivered_artifact
            and rounds >= 2
        )
    ):
        flags.append("token_burn")
        score += 20 if (burn_tok < 45_000 and tot_tok < 250_000) else 30

    slow_thr = 45_000 if has_heavy_tool else 20_000
    eff_slow_ms = max(0, int(ttfr_ms or 0)) if int(ttfr_ms or 0) > 0 else wall
    if str(trigger_kind or "") not in ("art_bg", "bg_task") and eff_slow_ms >= slow_thr:
        flags.append("slow_turn")
        score += 15 if eff_slow_ms < slow_thr * 2 else 25
    if int(ttfr_ms or 0) > 0 and (wall - int(ttfr_ms or 0)) >= 5_000:
        flags.append("slow_epilogue")
        score += 10

    if rounds >= 2 and pt >= 6_000 and cache_pct < 25.0:
        flags.append("cache_drop")
        score += 15

    if int(grounding_retries or 0) > 0:
        flags.append("grounding_retry")
        score += 20

    if int(unlinked_broken or 0) > 0:
        flags.append("broken_link")
        score += 15

    active_ms = max(0, int(llm_ms or 0)) + max(0, int(tools_ms or 0))
    eff_work_ms = active_ms if active_ms > 0 else wall
    if (
        trigger_kind in ("context_ai", "spontaneous")
        and suppressed_reason == "silent_opt_out"
        and (tcalls >= 2 or rounds >= 2 or eff_work_ms >= 15_000 or burn_tok >= 12_000)
    ):
        flags.append("wasted_autonomy")
        score += 15

    _is_tiny_backchannel = 0 < int(trigger_text_len or 0) <= 10
    _is_post_queue_dedup = int(queue_wait_ms or 0) >= 5_000
    if (
        trigger_kind == "direct"
        and suppressed_reason == "silent_opt_out"
        and not has_delivered_artifact
        and not error
        and not _is_tiny_backchannel
        and not _is_post_queue_dedup
    ):
        flags.append("direct_silent_opt_out")
        score += 20

    if tcalls >= 3 and final_text_len < 120 and not has_delivered_artifact and not error:
        flags.append("heavy_tools_short_reply")
        score += 15

    # Observe accidental glued Cyrillic BPE garbage without mutating outgoing text via regex
    if final_text and _has_glued_bpe_tail(final_text):
        flags.append("bpe_glitch")
        score += 20

    anomaly_score = min(100, score)
    categories = {"technical": [], "resources": [], "execution_review": []}
    for flag in flags:
        group = ("technical" if flag in {"error", "tool_error", "broken_link", "bpe_glitch"} else
                 "execution_review" if flag in {"heavy_tools_short_reply", "wasted_autonomy", "direct_silent_opt_out", "grounding_retry"}
                 else "resources")
        categories[group].append(flag)
    efficiency = {
        "anomalies": categories,
        "total_tokens": tot_tok,
        "effective_tokens": eff_tok,
        "batching_efficiency_pct": batching_eff_pct,
        "unbatched_extra_calls": _unbatched_extra,
        "cache_hit_pct": cache_pct,
        "reasoning_share_pct": round(100.0 * rt / ct, 1) if (ct > 0 and rt > 0) else 0.0,
        "tokens_per_char": round(tot_tok / max(1, final_text_len), 1) if final_text_len > 0 else 0.0,
        "llm_time_pct": round(100.0 * llm_ms / max(1, wall), 1) if wall > 0 else 0.0,
        "tools_time_pct": round(100.0 * tools_ms / max(1, wall), 1) if wall > 0 else 0.0,
        "recall_time_pct": round(100.0 * recall_ms / max(1, wall), 1) if wall > 0 else 0.0,
        "tools_per_round": round(tcalls / max(1, rounds), 2) if rounds > 0 else 0.0,
        "has_heavy_tool": has_heavy_tool,
    }
    return flags, anomaly_score, efficiency
