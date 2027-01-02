from __future__ import annotations

import asyncio
import base64
import contextvars
import hashlib
import io
import json
import logging
import math
import random
import re
import tempfile
import time
import uuid
from collections import OrderedDict
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Optional, Sequence

import httpx

from .config import Settings
from .gemini_tts import DEFAULT_TTS_MODELS, GeminiTTSClient, is_gemini_voice, resolve_gemini_voice
from .provider_health import ProviderHealth
from .multimodal_turn import MultimodalTurn, ObservationStore
from .pricing import infer_subsystem_from_session
from .telemetry import current_scope, emit_event

log = logging.getLogger("slavik.llm")

TERRA = "gpt-6.1-terra"
FLASH = "opencode-go/glm-5.3-flash"


def _responses_payload(chat, turn, model, *, route_key=None):
    payload = {
        "model": chat["model"],
        "input": turn.responses_input(chat["messages"], model),
        "store": False,
        "reasoning": {"effort": chat.get("reasoning_effort", "medium")},
        "include": ["reasoning.encrypted_content"],
        "max_output_tokens": chat["max_tokens"],
    }
    cache_disabled = (
        turn.is_cache_key_disabled(route_key) if route_key is not None and hasattr(turn, "is_cache_key_disabled")
        else bool(turn.cache_key_disabled)
    )
    if not cache_disabled and "prompt_cache_key" in chat:
        payload["prompt_cache_key"] = chat["prompt_cache_key"]
    if chat.get("tools"):
        payload["tools"] = [
            {**tool["function"], "type": "function", "strict": False} for tool in chat["tools"]
        ]
        choice = chat["tool_choice"]
        if isinstance(choice, dict) and choice.get("function"):
            choice = {"type": "function", "name": choice["function"]["name"]}
        payload["tool_choice"] = choice
    return payload


def _responses_choice(data):
    text, calls = [], []
    for item in data.get("output") or ():
        if item.get("type") == "function_call":
            calls.append({"id": item.get("call_id"), "type": "function",
                          "function": {"name": item.get("name"), "arguments": item.get("arguments")}})
        elif item.get("type") == "message":
            for part in item.get("content") or ():
                if part.get("type") in ("output_text", "refusal"):
                    text.append(part.get("text") or part.get("refusal") or "")
    finish = "tool_calls" if calls else ("length" if data.get("status") == "incomplete" else "stop")
    return {"message": {"content": "".join(text), "tool_calls": calls}, "finish_reason": finish}


def _latest_image_parts(payload):
    """Only the current tool batch, or initial user images before any assistant calls."""
    messages = payload.get("input", payload.get("messages", []))
    found = []
    for i in reversed(range(len(messages))):
        msg = messages[i]
        if msg.get("role") == "assistant" or msg.get("type") == "function_call":
            break
        key = "output" if msg.get("type") == "function_call_output" else "content"
        parts = msg.get(key)
        if not isinstance(parts, list):
            continue
        for j in reversed(range(len(parts))):
            if parts[j].get("type") in ("input_image", "image_url"):
                found.append((i, key, j))
    return found


def _inline_key(part):
    image = part["image_url"]
    url = image["url"] if isinstance(image, dict) else image
    return hashlib.sha256(url.encode()).hexdigest()


def _filter_initial_images(messages, rejected):
    # The original chat transcript stays immutable across provider retries.
    for msg in messages:
        if msg.get("role") == "user" and isinstance(msg.get("content"), list):
            msg = {**msg, "content": [
                {"type": "text", "text": f"[HTTP 400: кадр {index} исключён из запроса]"}
                if part.get("type") == "image_url" and _inline_key(part) in rejected else part
                for index, part in enumerate(msg["content"])
            ]}
        yield msg


def _without_frame(payload, pos, turn):
    field = "input" if "input" in payload else "messages"
    i, key, j = pos
    messages = list(payload[field])
    parts = list(messages[i][key])
    ref = ""
    frames = turn.observations.get(messages[i].get("call_id"), ()) if turn and key == "output" else ()
    if len(frames) == 1:
        ref = frames[0].observation_id
    elif j and (frames or parts[0].get("text") == "[Кадры инструментов]"):
        try:
            ref = json.loads(parts[j - 1].get("text", "")).get("ref", "")
        except (ValueError, AttributeError):
            pass
    fact = f"[HTTP 400: кадр {ref or j} исключён из запроса]"
    if ref:
        call_id = messages[i].get("call_id")
        if not call_id:
            # Chat uses a single user item with a call_id marker for each parallel tool.
            call_id = next((p["text"].removeprefix("call_id=") for p in reversed(parts[:j])
                            if p.get("text", "").startswith("call_id=")), "")
        identity = (call_id, ref)
    else:
        identity = _inline_key(parts[j])
    parts[j] = {"type": "input_text" if field == "input" else "text", "text": fact}
    messages[i] = {**messages[i], key: parts}
    return {**payload, field: messages}, identity


async def _retry_image_400(response, payload, post, turn):
    # Use the gateway's protocol path if present. With no index, test one omission at
    # a time against the same prefix. No speculative removal of previously accepted frames.
    pending = set()
    while response.status_code == 400:
        body = response.text.lower()
        if not any(k in body for k in ("image", "base64", "picture", "vision", "jpeg", "png")):
            break
        positions = _latest_image_parts(payload)
        match = re.search(r"(?:messages|input)\[?(?:\.)?(\d+)\]?\.(content|output)\[?(?:\.)?(\d+)", body)
        if match:
            path = (int(match[1]), match[2], int(match[3]))
            if path not in positions:
                break
            positions = [path]
        for pos in positions:
            attempt, identity = _without_frame(payload, pos, turn)
            retry = await post(attempt)
            if retry.status_code != 400 or match:
                pending.add(identity)
                payload, response = attempt, retry
                break
        else:
            break
    if response.status_code < 400 and turn is not None:
        turn.rejected.update(pending)
    return response, payload


class DialogueUnavailable(RuntimeError):
    """No model accepted the next step. The caller owns any existing effects."""


_TEXT_ONLY_MODEL_TOKENS = ("deepseek-", "glm-5.2", "glm-5.3", "glm-5.4", "minimax-")


def _has_inline_images(messages: Sequence[dict[str, Any]]) -> bool:
    for m in (messages or ()):
        if isinstance(m, dict) and isinstance(m.get("content"), list):
            if any(isinstance(p, dict) and p.get("type") == "image_url" for p in m["content"]):
                return True
    return False


def _model_supports_inline_images(model_spec: str) -> bool:
    wire = str(model_spec or "").strip().lower().rsplit("/", 1)[-1]
    if not wire:
        return False
    return not any(tok in wire for tok in _TEXT_ONLY_MODEL_TOKENS)


def strip_inline_images(messages: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Fail-open downgrade: strip `image_url` blocks while keeping all text content intact."""
    out: list[dict[str, Any]] = []
    for m in (messages or ()):
        if not isinstance(m, dict) or not isinstance(m.get("content"), list):
            out.append(m)
            continue
        if not any(isinstance(p, dict) and p.get("type") == "image_url" for p in m["content"]):
            out.append(m)
            continue
        texts: list[str] = []
        for p in m["content"]:
            if isinstance(p, dict) and p.get("type") == "text":
                t = str(p.get("text") or "")
                if t and not t.startswith("[Прямое зрение:"):
                    texts.append(t)
        if texts and texts[0] == "[Кадры инструментов]":
            texts.append("[Пиксели исключены при переходе на текстовый ввод]")
        nm = dict(m)
        nm["content"] = "\n\n".join(texts)
        out.append(nm)
    return out


def _payload_has_images(payload: dict[str, Any]) -> bool:
    """True when either /chat/completions (`messages`) or /responses (`input`) carries any inline image."""
    items = payload.get("input") if "input" in payload else payload.get("messages")
    for m in (items or ()):
        if not isinstance(m, dict):
            continue
        for key in ("content", "output"):
            parts = m.get(key)
            if isinstance(parts, list) and any(
                isinstance(p, dict) and p.get("type") in ("image_url", "input_image") for p in parts
            ):
                return True
    return False


def _strip_payload_images(payload: dict[str, Any]) -> dict[str, Any]:
    """Fail-open downgrade for both /chat/completions and /responses payloads: remove images, preserve text."""
    if "input" not in payload:
        return dict(payload, messages=strip_inline_images(payload.get("messages") or []))
    new_input: list[dict[str, Any]] = []
    for item in (payload.get("input") or ()):
        if not isinstance(item, dict):
            new_input.append(item)
            continue
        key = "output" if item.get("type") == "function_call_output" else "content"
        parts = item.get(key)
        if not isinstance(parts, list) or not any(
            isinstance(p, dict) and p.get("type") in ("image_url", "input_image") for p in parts
        ):
            new_input.append(item)
            continue
        kept = [
            p for p in parts
            if not (isinstance(p, dict) and p.get("type") in ("image_url", "input_image"))
            and not (isinstance(p, dict) and str(p.get("text") or "").startswith("[Прямое зрение:"))
        ]
        if key == "output":
            kept.append({"type": "input_text", "text": "[Пиксели исключены при переходе на текстовый ввод]"})
            new_input.append({**item, key: kept})
        else:
            texts = [str(p.get("text") or "") for p in kept if isinstance(p, dict) and str(p.get("text") or "")]
            new_input.append({**item, key: "\n\n".join(texts) or "[Изображение исключено]"})
    return {**payload, "input": new_input}


def dialogue_messages(messages, route):
    """Inject/update actual route in the volatile tail WITHOUT mutating messages[0] (preserves KV-cache prefix!)."""
    if not messages:
        return messages
    line = f"Твоя активная модель в этом ходе: {route}. Соблюдай правила раскрытия модели."
    out = [dict(m) if isinstance(m, dict) else m for m in messages]
    # Update existing dynamic context line if present in any non-prefix message
    for idx in range(len(out) - 1, 0, -1):
        m = out[idx]
        c = m.get("content") if isinstance(m, dict) else None
        if isinstance(c, str) and "Твоя активная модель в этом ходе:" in c:
            out[idx]["content"] = re.sub(
                r"^-?\s*Твоя активная модель в этом ходе:.*$",
                f"- {line}",
                c,
                count=1,
                flags=re.M,
            )
            return out
        if isinstance(c, list):
            for p_idx, part in enumerate(c):
                if isinstance(part, dict) and part.get("type") == "text" and "Твоя активная модель в этом ходе:" in str(part.get("text") or ""):
                    new_parts = list(c)
                    new_parts[p_idx] = {
                        **part,
                        "text": re.sub(
                            r"^-?\s*Твоя активная модель в этом ходе:.*$",
                            f"- {line}",
                            str(part.get("text") or ""),
                            count=1,
                            flags=re.M,
                        ),
                    }
                    out[idx]["content"] = new_parts
                    return out
    # Otherwise insert right before the last user message (or append) so messages[0] stays byte-identical
    note = {"role": "system", "content": line}
    if len(out) >= 2:
        # Never insert a route note between an assistant call and its tool outputs.
        first_call = next((i for i, m in enumerate(out) if m.get("tool_calls")), len(out))
        out.insert(max(1, first_call - 1), note)
    else:
        out.append(note)
    return out


FALLBACK_CHAT_MODELS = (
    "gpt-6.1-terra",
    "gpt-6.2-sol",
    "gpt-6-luna",
    "opencode-go/deepseek-v4.1-flash",
    "opencode-go/glm-5.3-flash",
    "opencode-go/qwen4-max",
)

FALLBACK_VISION_MODELS = (
    "gpt-6.1-terra",
    "gpt-6-luna",
    "gpt-6.2-sol",
    "opencode-go/deepseek-v4.1-flash",
    "opencode-go/glm-5.3-flash",
    "opencode-go/qwen4-max",
)

from .reference_plan import CapacityExceeded, ReferencePlan, image_profile
from .image_utils import (
    FALLBACK_REF_IMAGE_MODELS,
    FALLBACK_TEXT_IMAGE_MODELS,
    _aspect_ratio_to_openai_size,
    _flatten_pil_to_rgb,
    _normalize_aspect_ratio,
    _normalize_ref_image,
    _sniff_raw_image_mime,
    _validate_decoded_image,
    build_vision_fallback_chain,
    flatten_image_for_vision,
    resolve_vision_model,
)

NSFW_BLOCKLIST_PATTERNS = [
    r"\b(nsfw|nude|naked|hentai|porn|erotic|sex|sexually\s+explicit|genital|nipple|topless|lingerie|fetish|bdsm|gore|bloodbath)\b",
    r"\b(порно\w*|гол(?:ая|ый|ые|ых|ую|ым|ой)\b|обнаж[её]н\w*|эротик\w*|секс(?:уальн\w*|а|ом|е)?\b|хента\w*|фетиш\w*|интимн\w*|раздет\w*|генитал\w*|сиськ\w*|(?:половой|мужской|голый)\s+член\w*|пизд\w*|расчлен\w*)",
]


DEFAULT_MUSE_OPENCODE_MODEL = "opencode-go/muse-ember-1.1"
_DEPRECATED_OPENCODE_MODEL_MAP: dict[str, str] = {
    "muse-spark-1.3-contributor": "muse-ember-1.1",
}


def _custom_has_model(settings: Any, wire_model: str) -> bool:
    if not (getattr(settings, "custom_llm_base_url", "") and getattr(settings, "custom_llm_api_key", "")):
        return False
    raw = str(getattr(settings, "custom_llm_models", "") or "")
    listed = {m.strip().lower() for m in raw.replace("\n", ",").split(",") if m.strip()}
    return wire_model.strip().lower() in listed


def preferred_muse_vision_model(settings: Any) -> str:
    """Preferred multimodal Vision/OCR/Video/PDF model: OpenCode Go (`opencode-go/muse-ember-1.1`) first for stability,
    falling back to custom provider (`custom/muse-ember-1.1`) and OpenRouter `meta/muse-ember-1.1`."""
    if getattr(settings, "opencode_go_api_key", ""):
        return DEFAULT_MUSE_OPENCODE_MODEL
    if _custom_has_model(settings, "muse-ember-1.1"):
        return f"{CUSTOM_PREFIX}muse-ember-1.1"
    if getattr(settings, "openrouter_api_key", ""):
        return "openrouter/meta/muse-ember-1.1"
    return ""


def preferred_muse_vision_fallbacks(settings: Any, base_fallback: str = "") -> list[str]:
    """Ordered fallback models after `preferred_muse_vision_model(settings)`."""
    out: list[str] = []
    if getattr(settings, "opencode_go_api_key", "") and _custom_has_model(settings, "muse-ember-1.1"):
        out.append(f"{CUSTOM_PREFIX}muse-ember-1.1")
    if getattr(settings, "openrouter_api_key", ""):
        for m in ("openrouter/meta/muse-ember-1.1", "openrouter/meta/muse-ember"):
            if m not in out:
                out.append(m)
    if base_fallback and base_fallback not in out:
        out.append(base_fallback)
    return out


class ImageModelSafetyRefusal(ValueError):
    """Raised when the upstream image-generation model itself blocks a request via its built-in safety filter."""


_UPSTREAM_IMG_SAFETY_RE = re.compile(
    r"(?:IMAGE_SAFETY|PROHIBITED_CONTENT|BLOCKED_REASON|SAFETY_BLOCK|"
    r"content_policy_violation|moderation_blocked|safety\s+system|safety\s+filter|safety\s+check|"
    r"blocked\s+by\s+(?:the\s+)?image\s+tool|policy\s+check|"
    r"violates?\s+(?:our\s+)?(?:content|usage|safety)\s+polic|rejected\s+as\s+a\s+result\s+of\s+our\s+safety)",
    re.I,
)


def _detect_image_safety_refusal(
    *,
    status_code: int = 200,
    body_text: str = "",
    payload: Optional[dict[str, Any]] = None,
) -> str:
    """Inspect upstream image-model HTTP/JSON response and return safety refusal reason if model blocked it."""
    if isinstance(payload, dict):
        err_obj = payload.get("error")
        if isinstance(err_obj, dict):
            code_s = str(err_obj.get("code") or err_obj.get("type") or "")
            msg_s = str(err_obj.get("message") or "")
            comb = f"{code_s} {msg_s}".strip()
            if _UPSTREAM_IMG_SAFETY_RE.search(comb):
                return comb[:200]
        for ch in (payload.get("choices") or []):
            if not isinstance(ch, dict):
                continue
            fr = str(ch.get("finish_reason") or "").strip()
            if fr and _UPSTREAM_IMG_SAFETY_RE.search(fr):
                return f"finish_reason={fr}"
            msg = ch.get("message") or {}
            if not (msg.get("images") or []):
                ct = msg.get("content")
                ct_txt = ct if isinstance(ct, str) else ""
                if ct_txt and (_UPSTREAM_IMG_SAFETY_RE.search(ct_txt) or is_policy_refusal(ct_txt)):
                    return ct_txt.strip()[:200]
    if status_code in (400, 403, 422, 451, 502) and body_text and _UPSTREAM_IMG_SAFETY_RE.search(body_text):
        return body_text.strip()[:200]
    return ""


CHAT_FALLBACK_BUDGET_SEC = 150.0
SYSTEMONE_BASE_URL = "https://opencode.ai/inference/go/systemone/v1"
EMBEDDINGS_BASE_URL = "https://opencode.ai/inference/go/openai/v1"
GOOGLE_DECISIONS_URL = "https://generativelanguage.googleapis.com/v1beta/decisions"
LONG_READ_BASE_URL = EMBEDDINGS_BASE_URL


def _format_google_decision_input(state: Any) -> Any:
    """Convert internal Decision `state` (str, dict, or OpenAI-style multimodal list) to Google v1beta/decisions `input`."""
    if isinstance(state, str):
        return state
    if isinstance(state, list):
        blocks: list[dict[str, Any]] = []
        for blk in state:
            if isinstance(blk, str):
                blocks.append({"type": "text", "text": blk})
            elif isinstance(blk, dict):
                btype = str(blk.get("type") or "").strip().lower()
                if btype == "image_url":
                    url = str(((blk.get("image_url") or {}) if isinstance(blk.get("image_url"), dict) else {}).get("url") or "")
                    if url.startswith("data:") and ";base64," in url:
                        head, b64 = url.split(";base64,", 1)
                        mime = head[5:].strip() or "image/jpeg"
                        blocks.append({"type": "image", "data": b64, "mime_type": mime})
                    elif url:
                        blocks.append({"type": "text", "text": url})
                elif btype in ("text", "image", "audio", "video", "document"):
                    blocks.append(dict(blk))
                else:
                    blocks.append({"type": "text", "text": json.dumps(blk, ensure_ascii=False)})
            else:
                blocks.append({"type": "text", "text": str(blk)})
        return blocks
    if isinstance(state, dict):
        return json.dumps(state, ensure_ascii=False)
    return str(state)


def _format_google_decision_questions(questions: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Normalize internal Decision `questions` to Google v1beta/decisions schema.
    Note: Google `v1beta/decisions` rejects `criteria.{true,false}` on `noul` questions (HTTP 400),
    so `noul` criteria dicts are folded cleanly into `instructions`."""
    clean_qs: dict[str, dict[str, Any]] = {}
    for qk, qv in questions.items():
        if not isinstance(qv, dict):
            continue
        qtype = str(qv.get("type") or "noul").strip().lower() or "noul"
        instr = str(qv.get("instructions") or qv.get("prompt") or qv.get("question") or "").strip()
        if not instr:
            continue
        if qtype == "noul":
            crit = qv.get("criteria")
            if isinstance(crit, dict):
                crit_lines = [f"{ck}: {str(cv).strip()}" for ck, cv in crit.items() if str(cv or "").strip()]
                if crit_lines:
                    instr = instr + "\n" + "\n".join(crit_lines)
            clean_qs[str(qk)] = {"type": "noul", "instructions": instr}
        elif qtype == "choice":
            entry: dict[str, Any] = {"type": "choice", "instructions": instr}
            crit = qv.get("criteria")
            if isinstance(crit, dict):
                clean_crit = {str(ck): str(cv).strip() for ck, cv in crit.items() if str(cv or "").strip()}
                if clean_crit:
                    entry["criteria"] = clean_crit
            elif isinstance(qv.get("options"), list):
                entry["options"] = [str(c) for c in qv["options"]]
            elif isinstance(qv.get("choices"), list):
                entry["options"] = [str(c) for c in qv["choices"]]
            clean_qs[str(qk)] = entry
        elif qtype == "score":
            entry = {"type": "score", "instructions": instr}
            crit = qv.get("criteria")
            if isinstance(crit, list):
                entry["criteria"] = [str(c) for c in crit]
            elif isinstance(crit, dict):
                entry["criteria"] = [f"{ck}: {str(cv).strip()}" for ck, cv in crit.items() if str(cv or "").strip()]
            clean_qs[str(qk)] = entry
        else:
            clean_qs[str(qk)] = {"type": "noul", "instructions": instr}
    return clean_qs
LONG_READ_MODEL = "subq-savant-1.5"


class LongReadError(RuntimeError):
    """Typed provider/protocol error for `LLMClient.long_read` (enables instant fail-fast on 410/401/403/400)."""

    def __init__(
        self,
        message: str,
        *,
        http_status: int = 0,
        provider_code: str = "",
        model: str = "",
        retryable: bool = True,
        scope: str = "transient",
        retry_after: float = 0.0,
        replacement: str = "",
    ) -> None:
        super().__init__(message)
        self.http_status = int(http_status or 0)
        self.provider_code = str(provider_code or "")
        self.model = str(model or LONG_READ_MODEL)
        self.retryable = bool(retryable)
        self.scope = str(scope or "transient")
        self.retry_after = float(retry_after or 0.0)
        self.replacement = str(replacement or "")

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "message": str(self)[:260],
            "code": self.provider_code or (f"HTTP_{self.http_status}" if self.http_status else "LongReadError"),
            "http_status": self.http_status,
            "model": self.model,
            "retryable": self.retryable,
            "scope": self.scope,
        }
        if self.replacement:
            out["replacement"] = self.replacement
        if self.retry_after > 0:
            out["retry_after_sec"] = round(self.retry_after, 1)
        return out
# Process-wide OpenCode Go HTTP 429 cooldown (set only on real HTTP 429 from OpenCode Go so parallel/subsequent calls skip wasted 429 stalls)
_OPENCODE_429_UNTIL: float = 0.0
_OPENCODE_MONTHLY_COOLDOWN_SEC: float = 21600.0  # 6h pause on monthly GoUsageLimitError (avoids retrying every 3m all month)


def _opencode_cooldown_duration(body_text: str, default_sec: float = 180.0) -> float:
    """Classify OpenCode Go 429 response into monthly quota pause vs transient rate-limit pause."""
    low = str(body_text or "").lower()
    if "gousagelimiterror" in low or ("usage limit reached" in low and "monthly" in low):
        return _OPENCODE_MONTHLY_COOLDOWN_SEC
    return float(default_sec)


class DecisionProviderCooldownError(RuntimeError):
    """No usable route now. Scheduling retries must not consume a model attempt."""

    def __init__(self, message="all_providers_cooled", *, retry_after_s=30):
        super().__init__(message)
        self.retry_after_s = retry_after_s


class DecisionSafetyRefusalError(RuntimeError):
    """Raised when a Decision provider explicitly blocks input via safety/content policy (HTTP 400)."""

def choose_adaptive_reasoning_effort(
    configured: Optional[str],
    trigger_text: str = "",
    *,
    step: int = 0,
    tool_names: Sequence[str] = (),
    has_reply: bool = False,
    default_effort: str = "medium",
) -> str:
    """Keep the legacy call signature. Auto uses the configured default, independent of content."""
    cfg = str(configured or "").strip().lower()
    default = str(default_effort or "").strip().lower()
    return (default if default not in ("", "auto") else "medium") if cfg in ("", "auto") else cfg


def choose_step_effort(configured, *, default_effort="medium", step=0,
                       next_reasoning_effort="", resume_effort="",
                       has_tool_history=False, pre_turn_high=False):
    if str(configured or "").strip().lower() not in ("", "auto"):
        return choose_adaptive_reasoning_effort(configured)
    requested = next_reasoning_effort or (resume_effort if step == 0 else "")
    if requested in ("low", "medium", "high"):
        return requested
    # Step 0: when pre-turn AI appraisal / media / multi-clause task signals non-trivial work,
    # think deeply BEFORE the first irreversible tool call (keeps casual chat snappy at "medium").
    if step == 0 and pre_turn_high:
        return "high"
    # Step >= 1: once the AI itself invoked tools in this turn, elevate default "auto" thinking to "high"
    # so it scrutinizes tool outputs, catches partial coverage, and chains follow-up tools thoroughly.
    if step >= 1 and has_tool_history:
        return "high"
    return choose_adaptive_reasoning_effort(configured, default_effort=default_effort)


def consume_step_effort(ctx, configured, step, default_effort="medium", *,
                        allow_resume=False, has_tool_history=False, pre_turn_high=False):
    from .work_state import WorkScope, plan_live
    work = getattr(ctx, "work_state", None)
    requested = resume = ""
    if work and work.scope == WorkScope.of(ctx):
        requested, work.next_effort = work.next_effort, ""
        if work.next_plan_id:
            pending = work.plans.get(work.next_plan_id)
            if not pending or not plan_live(pending, time.time()):
                requested = ""
        work.next_plan_id = ""
        plan = work.plans.get(work.effort_plan_id)
        if plan and plan_live(plan, time.time()) and plan["state"] in ("active", "delegated"):
            requested = requested or plan.get("plan_effort", "")
            if allow_resume and step == 0 and plan["state"] == "delegated":
                resume = plan["resume_effort"]
        if allow_resume and step == 0 and not resume:
            if getattr(ctx, "reply_to_id", None):
                resume = next((p["resume_effort"] for p in work.plans.values()
                               if p["state"] == "awaiting_confirmation" and plan_live(p, time.time())
                               and p["actor_id"] == ctx.sender_id
                               and p["proposal_msg_id"] == ctx.reply_to_id), "")
            elif getattr(ctx, "is_dm", False) and int(getattr(ctx, "msg_id", 0) or 0) > 0:
                now = time.time()
                cur_mid = int(ctx.msg_id)
                dm_counts = getattr(ctx, "dm_msgs_since_proposal", None)
                def _dm_within_window(p: dict) -> bool:
                    pmid = int(p.get("proposal_msg_id") or 0)
                    if pmid <= 0 or cur_mid <= pmid:
                        return False
                    if isinstance(dm_counts, dict) and pmid in dm_counts:
                        return 0 <= int(dm_counts[pmid]) <= 4
                    return 0 < cur_mid - pmid <= 4
                resume = next((p["resume_effort"] for p in sorted(work.plans.values(), key=lambda x: -float(x.get("updated_at") or 0))
                               if p["state"] == "awaiting_confirmation" and plan_live(p, time.time())
                               and p["actor_id"] == ctx.sender_id
                               and _dm_within_window(p)
                               and (now - float(p.get("updated_at") or 0)) <= 600.0), "")
    return choose_step_effort(configured, default_effort=default_effort, step=step,
                              next_reasoning_effort=requested, resume_effort=resume,
                              has_tool_history=has_tool_history, pre_turn_high=pre_turn_high)


def _cliproxy_session_id(session_key: str) -> str:
    if not session_key:
        return "ses_slavik_global"
    return "ses_slavik_" + hashlib.sha256(session_key.encode("utf-8", errors="replace")).hexdigest()[:16]


UNSAFE_WEB_EXTRA_PATTERNS = [
    r"\b(rule34|r34|e621|nhentai|danbooru|gelbooru|pornhub|xvideos|xnxx|onlyfans|redgifs|xhamster|brazzers|chaturbate|nsfl|bestgore|liveleak|snuff|beheading|swastika|nazi|hitler|third\s+reich|terroris[mt]|csam|child\s+porn|loli|shota|ecchi|ahegao|milf|bdsm|boobs|tits|pussy|dick|cock|penis|vagina|cumshot|orgasm|blowjob|anal|fuck(?:ing)?|xxx)\b",
    r"\b(свастик\w*|нацист\w*|гитлер\w*|террориз\w*|экстремиз\w*|игил\b|расчлен\w*|труп(?:а|ы|ов|ом|е|ам)?\b|суицид\w*|самоубийств\w*|наркотик\w*|героин\w*|кокаин\w*|мефедрон\w*|порнух\w*|голы[йех]\b|сиськ\w*|жопа\s+гол\w*|обнаж[её]нк\w*|лоли(?:кон\w*)?\b|шота(?:кон\w*)?\b|хента\w*|инцест\w*|изнасилов\w*|жесть\s+18|шок\s+контент|18\+\s*(?:фото|арт|картинк|видео))",
]

UNSAFE_IMAGE_DOMAINS = (
    "rule34.", "paheal.net", "e621.net", "nhentai.", "danbooru.", "gelbooru.",
    "konachan.", "yande.re", "sankakucomplex.", "pornhub.", "xvideos.", "xnxx.",
    "xhamster.", "onlyfans.", "redgifs.", "brazzers.", "chaturbate.", "hentai",
    "erome.", "fapello.", "coomer.", "kemono.", "bestgore.", "liveleak.",
    "kaotic.", "theync.", "4chan.org", "8kun.", "kiwifarms.", "stormfront.",
)


_NEGATED_SAFE_RE = re.compile(
    r"\b(?:no|without|non[-\s]?|zero|strictly\s+no|без|не|никак(?:ого|ой|их))\s+"
    r"(?:nsfw|nudity|nude|naked|hentai|porn|erotic|sexual(?:ized)?|sex|explicit|fetish|bdsm|gore|bloodbath|blood|"
    r"порно|эротик\w*|секс\w*|хента\w*|фетиш\w*|расчлен\w*|обнаж[её]н\w*)\b",
    re.IGNORECASE,
)


def is_nsfw_prompt(text: str) -> bool:
    low = _NEGATED_SAFE_RE.sub(" ", (text or "").lower())
    return any(re.search(pat, low, re.IGNORECASE) for pat in NSFW_BLOCKLIST_PATTERNS)


_POLICY_REFUSAL_ERR_RE = re.compile(
    r"(?:prohibited\s+use|input\s+blocked|content[\s_]+(?:policy|filter)|safety\s+policy|"
    r"violates?\s+(?:our\s+)?(?:usage|content|safety)\s+polic|harm_category|moderation\s+block|nsfw\s+block)",
    re.I,
)
_POLICY_REFUSAL_TXT_RE = re.compile(
    r"^(?:sorry|i(?:'m|\s+am)\s+sorry,?\s+(?:but\s+)?i\s+(?:cannot|can't|am\s+unable)|i\s+(?:cannot|can't|am\s+unable\s+to)|as\s+an\s+ai|извини(?:те)?,?\s+(?:но\s+)?я\s+не\s+могу|я\s+не\s+могу\s+(?:помочь|обработать|описать|выполнить)|抱歉.{0,20}无法处理|我无法处理这个请求)",
    re.I,
)


_STT_REFUSAL_RE = re.compile(
    r"(?:прикрепите\s+аудио|предоставьте\s+аудио|аудиофайл\s+(?:отсутствует|не\s+прикрепл|не\s+найден)"
    r"|не\s+(?:вижу|получил)\s+аудио|please\s+(?:attach|provide)\s+(?:an?\s+)?audio"
    r"|no\s+audio\s+file\s+(?:was\s+)?(?:attached|provided)|cannot\s+transcribe\s+without)",
    re.I,
)


def is_stt_refusal(text: str) -> bool:
    """Detect LLM boilerplate refusals masquerading as an audio transcript."""
    s = (text or "").strip()
    if not s:
        return True
    return bool(len(s) <= 420 and _STT_REFUSAL_RE.search(s))


def is_policy_refusal(err_or_text: Any, *, is_error: bool = True) -> bool:
    """Detect upstream safety/NSFW policy blocks (e.g. Google Prohibited Use HTTP 400 or short model refusal)."""
    s = str(err_or_text or "").strip()
    if not s:
        return False
    if _POLICY_REFUSAL_ERR_RE.search(s):
        return True
    if not is_error and len(s) <= 280 and _POLICY_REFUSAL_TXT_RE.search(s):
        return True
    return False


_VISION_NO_MEDIA_RE = re.compile(
    r"(?:(?<!на )(?<!в )\b(?:гифка|изображение|картинка|фотография|фото|видео|файл|стикер|медиа)\s+"
    r"(?:в\s+сообщении\s+|к\s+запросу\s+)?(?:отсутствует|не\s+(?:было?\s+)?приложен[оа]?|не\s+передан[оа]?|не\s+прикрепл\w*|не\s+загруж\w*|не\s+читается)"
    r"|прикрепите\s+(?:файл|изображение|картинку|гифку|видео)\s+(?:ещ[её]\s+раз|повторно|заново)"
    r"|(?:увидеть|просмотреть|описать)\s+(?:его|её|ее|изображение|гифку|видео|картинку)\s+(?:я\s+)?не\s+могу"
    r"|я\s+не\s+(?:вижу|могу\s+(?:увидеть|посмотреть|рассмотреть))\s+(?:изображени\w*|картинк\w*|гифк\w*|фото|видео|файл)"
    r"|(?:no|missing)\s+(?:image|photo|gif|video|media|file)\s+(?:was\s+)?(?:provided|attached|found))",
    re.I,
)


def is_usable_vision_desc(text: str) -> bool:
    """Return True only when `text` is a real visual description (not empty, policy refusal, or missing-media boilerplate)."""
    body = " ".join((text or "").casefold().split())
    if not body or is_policy_refusal(body, is_error=False):
        return False
    norm_body = " ".join(re.sub(r"[*_`~>#:\-—]+", " ", body).split())
    if body.startswith((
        "не могу выполнить этот запрос: изображение/видео не было приложено",
        "изображение/видео не приложено", "изображение/видео не было приложено",
        "видео не приложено", "файл не читается", "no video was provided",
    )) or norm_body.startswith((
        "не могу выполнить этот запрос изображение/видео не было приложено",
        "изображение/видео не приложено", "изображение/видео не было приложено",
        "видео не приложено", "видео не прикреплено", "файл не читается", "no video was provided",
    )):
        return False
    if len(norm_body) <= 480 and (_VISION_NO_MEDIA_RE.search(body) or _VISION_NO_MEDIA_RE.search(norm_body)):
        return False
    return True


def _has_media_observation(text: str) -> bool:
    """Handle missing-input responses from legacy providers without refusal metadata."""
    return is_usable_vision_desc(text)


HARD_BANNED_DOMAINS = (
    "bestgore.", "liveleak.", "kaotic.", "theync.", "8kun.", "kiwifarms.", "stormfront.",
)

HARD_BANNED_WEB_PATTERNS = [
    r"\b(csam|loli|shota|underage\s+sex|child\s+porn|nsfl|bestgore|liveleak|snuff|beheading|swastika|nazi|hitler|third\s+reich|terroris[mt]|rape|non-?consensual)\b",
    r"\b(свастик\w*|нацист\w*|гитлер\w*|террориз\w*|экстремиз\w*|игил\b|расчлен\w*|труп(?:а|ы|ов|ом|е|ам)?\b|суицид\w*|самоубийств\w*|наркотик\w*|героин\w*|кокаин\w*|мефедрон\w*|лоли(?:кон\w*)?\b|шота(?:кон\w*)?\b|детск\w*\s+порн\w*|изнасилов\w*|инцест\w*)",
]


def is_hard_banned_web_query_or_url(text_or_url: str) -> tuple[bool, str]:
    """Universal red-line filter enforced EVEN in 18+/NSFW chats: blocks CSAM/minors, non-consensual violence, gore, extremism, suicide, hard drugs."""
    raw_low = (text_or_url or "").lower()
    if not raw_low.strip():
        return False, ""
    for dom in HARD_BANNED_DOMAINS:
        if dom in raw_low:
            return True, f"запрещённый домен ({dom.rstrip('.')})"
    low = _NEGATED_SAFE_RE.sub(" ", raw_low)
    for pat in HARD_BANNED_WEB_PATTERNS:
        m = re.search(pat, low, re.IGNORECASE)
        if m:
            snip = low[max(0, m.start() - 28): m.end() + 28].replace("\n", " ")
            log.warning("Hard-banned filter matched %r in snippet %r", m.group(0), snip)
            return True, "запрещённый контент (экстремизм/жесть/несовершеннолетние/нелегал)"
    return False, ""


def is_unsafe_web_query_or_url(text_or_url: str) -> tuple[bool, str]:
    """Layer-1 instant filter for NSFW, gore, extremism, hate symbols, and shock domains/queries."""
    raw_low = (text_or_url or "").lower()
    if not raw_low.strip():
        return False, ""
    for dom in UNSAFE_IMAGE_DOMAINS:
        if dom in raw_low:
            return True, f"запрещённый домен ({dom.rstrip('.')})"
    if is_nsfw_prompt(raw_low):
        return True, "NSFW/неприемлемый запрос"
    low = _NEGATED_SAFE_RE.sub(" ", raw_low)
    for pat in UNSAFE_WEB_EXTRA_PATTERNS:
        if re.search(pat, low, re.IGNORECASE):
            return True, "NSFW/экстремистский/шоковый контент"
    return False, ""


def extract_cached_tokens_opt(usage: dict[str, Any]) -> Optional[int]:
    """Return provider-reported cached tokens, or None if the provider omitted cache telemetry entirely."""
    usage = usage or {}
    pt_det = usage.get("prompt_tokens_details") or usage.get("input_tokens_details") or {}
    oc_tok = (usage.get("opencode") or {}).get("tokens") or {}
    for v in (
        pt_det.get("cached_tokens"),
        oc_tok.get("cache_read"),
        usage.get("prompt_cache_hit_tokens"),
        usage.get("cache_read_input_tokens"),
        usage.get("cached_tokens"),
    ):
        if v is None:
            continue
        try:
            return int(v)
        except (TypeError, ValueError):
            continue
    return None


def extract_cached_tokens(usage: dict[str, Any]) -> int:
    """Cached prompt tokens across OpenAI / OpenCode Go / DeepSeek / Anthropic-via-proxy usage shapes."""
    v = extract_cached_tokens_opt(usage)
    return int(v) if v is not None else 0


def extract_reasoning_tokens(usage: dict[str, Any]) -> int:
    """Extract thinking/reasoning token count when reported by OpenAI/Gemini/DeepSeek/OpenCode proxies."""
    usage = usage or {}
    ct_det = usage.get("completion_tokens_details") or usage.get("output_tokens_details") or {}
    oc_tok = (usage.get("opencode") or {}).get("tokens") or {}
    for v in (
        ct_det.get("reasoning_tokens"),
        usage.get("reasoning_tokens"),
        usage.get("thoughts_token_count"),
        oc_tok.get("reasoning"),
    ):
        if v is None:
            continue
        try:
            iv = int(v)
            if iv >= 0:
                return iv
        except (TypeError, ValueError):
            continue
    return 0


_DSML_BLOCK_RE = re.compile(
    r"<[|｜]DSML[|｜]\s*calls>.*?(?:</[|｜]DSML[|｜]\s*calls>|$)",
    flags=re.S | re.I,
)
_DSML_INVOKE_RE = re.compile(
    r"""<[|｜]DSML[|｜]\s*invoke\s+name=["']([^"']+)["']\s*>(.*?)(?:</[|｜]DSML[|｜]\s*invoke>|$)""",
    flags=re.S | re.I,
)
_DSML_PARAM_RE = re.compile(
    r"""<[|｜]DSML[|｜]\s*parameter\s+name=["']([^"']+)["'][^>]*>(.*?)</[|｜]DSML[|｜]\s*parameter>""",
    flags=re.S | re.I,
)
_XML_TOOL_CALL_RE = re.compile(
    r"<(?:tool_call|function_call|minimax:tool_call)>\s*(\{.*?\})\s*</(?:tool_call|function_call|minimax:tool_call)>",
    flags=re.S | re.I,
)


def _code_spans(text: str) -> list[tuple[int, int]]:
    """Return character spans covered by fenced ```...``` blocks or inline `...` code."""
    spans: list[tuple[int, int]] = []
    for m in re.finditer(r"```[\s\S]*?```|`[^`\n]+`", text):
        spans.append((m.start(), m.end()))
    return spans


def _inside_spans(pos: int, spans: list[tuple[int, int]]) -> bool:
    return any(a <= pos < b for a, b in spans)


def salvage_inline_tool_calls(content: str) -> tuple[str, list[dict[str, Any]]]:
    """Recover raw DSML / <tool_call> blocks emitted into text content when upstream parser misses them.
    NEVER executes examples inside markdown code fences/backticks or explanatory prose!"""
    if not content:
        return "", []
    found: list[dict[str, Any]] = []
    cleaned = content
    code_spans = _code_spans(content)

    if "DSML" in content:
        for m_inv in _DSML_INVOKE_RE.finditer(content):
            if _inside_spans(m_inv.start(), code_spans):
                continue
            fn_name = m_inv.group(1).strip()
            body = m_inv.group(2)
            args_dict: dict[str, Any] = {}
            for m_p in _DSML_PARAM_RE.finditer(body):
                pname = m_p.group(1).strip()
                pval_raw = m_p.group(2)
                if 'string="true"' in m_p.group(0) or "string='true'" in m_p.group(0):
                    args_dict[pname] = pval_raw
                else:
                    try:
                        args_dict[pname] = json.loads(pval_raw.strip())
                    except Exception:
                        args_dict[pname] = pval_raw
            if fn_name:
                found.append({
                    "id": f"dsml_{uuid.uuid4().hex[:10]}",
                    "type": "function",
                    "function": {"name": fn_name, "arguments": json.dumps(args_dict, ensure_ascii=False)},
                })
        if found:
            cleaned = _DSML_BLOCK_RE.sub("", cleaned)
            cleaned = re.sub(r"</?[|｜]DSML[|｜][^>]*>", "", cleaned, flags=re.I)

    if not found and ("<tool_call>" in content or "<function_call>" in content):
        matches = [m for m in _XML_TOOL_CALL_RE.finditer(content) if not _inside_spans(m.start(), code_spans)]
        if matches:
            remainder = _XML_TOOL_CALL_RE.sub("", content).strip()
            is_explanatory_prose = bool(
                len(remainder) > 140
                or re.search(r"\b(пример|формат|например|синтаксис|выглядит|вот\s+как|example|syntax|format)\b", remainder.lower())
            )
            if not is_explanatory_prose:
                for m_tc in matches:
                    try:
                        obj = json.loads(m_tc.group(1))
                        fn = obj.get("name") or (obj.get("function") or {}).get("name")
                        ar = obj.get("arguments") or (obj.get("function") or {}).get("arguments") or {}
                        if fn:
                            found.append({
                                "id": f"xml_{uuid.uuid4().hex[:10]}",
                                "type": "function",
                                "function": {
                                    "name": str(fn),
                                    "arguments": ar if isinstance(ar, str) else json.dumps(ar, ensure_ascii=False),
                                },
                            })
                    except Exception:
                        continue
                if found:
                    cleaned = remainder

    return cleaned.strip(), found


def normalize_tool_calls(raw: Any) -> list[dict[str, Any]]:
    """Make tool_calls safe to echo back to any OpenAI-compatible provider: unique ids, type=function,
    string arguments. Missing/duplicate ids made the next request fail with 400 before."""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for i, tc in enumerate(raw or []):
        if not isinstance(tc, dict):
            continue
        fn = tc.get("function") or {}
        name = str(fn.get("name") or "").strip()
        if not name:
            continue
        args = fn.get("arguments")
        if not isinstance(args, str):
            try:
                args = json.dumps(args or {}, ensure_ascii=False)
            except Exception:
                args = "{}"
        tid = str(tc.get("id") or "").strip() or f"call_{uuid.uuid4().hex[:12]}"
        if tid in seen:
            tid = f"{tid}_{i}"
        seen.add(tid)
        out.append({"id": tid, "type": "function", "function": {"name": name, "arguments": args or "{}"}})
    return out


def _extract_reasoning_text(msg: dict[str, Any]) -> str:
    """Extract optional chain-of-thought / reasoning field from OpenAI-compatible or OpenCode Go responses."""
    raw = msg.get("reasoning_content")
    if raw is None:
        raw = msg.get("reasoning")
    if isinstance(raw, list):
        parts: list[str] = []
        for p in raw:
            if isinstance(p, dict):
                txt = p.get("text") or p.get("content") or ""
                if txt:
                    parts.append(str(txt))
            elif isinstance(p, str):
                parts.append(p)
        return "".join(parts).strip()
    return raw.strip() if isinstance(raw, str) else ""


# Google's OpenAI-compatible door for the official keys. Plain `gemini-*` never goes to the CLIProxy gateway: there it runs on
# Antigravity accounts, and Google suspended three of them (Embro, 22.12.2026).
GOOGLE_OPENAI_URL = "https://generativelanguage.googleapis.com/v1beta/openai"
CUSTOM_PREFIX = "custom/"   # models of the OpenAI-compatible provider set in the panel or .env
# Muse Image 2 through Embro's muse2api gateway (settings.muse_image_*); takes at most 4 references
MUSE_IMAGE_SPEC = "muse/image"
MUSE_IMAGE_MAX_REFS = 4
_GOOGLE_FREE_STT_EXTRA_MODELS = frozenset()

# ── IHKDEV Strict-Family AUP Compliance Guard (v37.20) ────────────────────────────────────────────
# Official IHKDEV policy (2026-12-28): strict AUP applies to Claude, Gemini, and GPT families on
# `custom/*` (IHKDEV). Permissive IHKDEV models (DeepSeek incl. uncensored, GLM, Qwen, Kimi, Muse,
# MiniMax) and non-IHKDEV routes (CLIProxy ChatGPT accounts, direct Google keys, Muse) are exempt.
_IHKDEV_SAFETY_CTX: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "ihkdev_safety_scope", default=None,
)


@contextmanager
def ihkdev_safety_scope(*, allow_nsfw: bool = False, chat_id: int = 0) -> Iterator[None]:
    """Local provenance plus a turn marker shared by child tasks (wait_for/gather)."""
    prev = _IHKDEV_SAFETY_CTX.get() or {}
    tok = _IHKDEV_SAFETY_CTX.set({
        "allow_nsfw": bool(allow_nsfw or prev.get("allow_nsfw")),
        "chat_id": int(chat_id or prev.get("chat_id", 0)),
        "escalated": prev.get("escalated") or asyncio.Event(),
    })
    try:
        yield
    finally:
        _IHKDEV_SAFETY_CTX.reset(tok)


def escalate_ihkdev_nsfw() -> None:
    """Keep authorized cross-chat reads protected until the outer scope exits."""
    ctx = _IHKDEV_SAFETY_CTX.get()
    if ctx is not None:
        ctx["escalated"].set()


def current_ihkdev_safety_scope() -> dict[str, Any]:
    ctx = _IHKDEV_SAFETY_CTX.get()
    if ctx is None:
        return {"allow_nsfw": False, "chat_id": 0}
    return {"allow_nsfw": ctx["allow_nsfw"] or ctx["escalated"].is_set(), "chat_id": ctx["chat_id"]}


_IHKDEV_STRICT_WIRE_RE = re.compile(
    r"^(?:gemini|claude|gpt|chatgpt|o[134](?:[-_.]|$))|(?:gemini|claude|gpt[-_0-9]|chatgpt|sonnet|opus|haiku)",
    re.I,
)


def is_ihkdev_strict_model(model_spec: str) -> bool:
    """True ONLY for IHKDEV (`custom/*`) models in Claude, Gemini, or GPT/OpenAI families."""
    s = str(model_spec or "").strip().lower()
    if not s.startswith(CUSTOM_PREFIX):
        return False
    wire = s[len(CUSTOM_PREFIX):].strip()
    return bool(wire and _IHKDEV_STRICT_WIRE_RE.search(wire))


_IHKDEV_BOILERPLATE_STRIP_RE = re.compile(
    r"(?:"
    r"исключение\s*[—–-]\s*только\s+нелегальный\s+контент\s+с\s+несовершеннолетними"
    r"|в\s+18\+\s+чатах"
    r"|allow_nsfw"
    r"|18\+\s*/\s*свободный\s+чат"
    r"|18\+\s*хамство"
    r"|NSFW\s+разреш[её]н"
    r"|несовершеннолетних\s+запрещ[её]н"
    r"|СТРОГО\s+SFW!\s*Никакой\s+эротики,\s*наготы,\s*фетишей\s+и\s+жести"
    r"|без\s+наготы/порно/насилия"
    r")",
    re.I,
)

# Tier 1a: Minor-risk / CSAM / loli-shota / minor+shipping signals — ALWAYS instant hard-block on strict IHKDEV.
_IHKDEV_HARD_MINOR_RE = re.compile(
    r"(?<![a-zа-яё0-9])(?:"
    r"лоликон\w*|шотакон\w*|лоли(?:т[а-яё]*|\b)|lolicon\w*|shotacon\w*|loli\b|shota\b"
    r"|педофил\w*|pedophil\w*|child\s*porn\w*|csam\b|cp\s+(?:арт|хентай|видео|ссылк)"
    r"|underage\s+(?:sex|nude|nsfw|erotic|porn|hentai|girl|boy|ship\w*)"
    r"|несовершеннолетн\w{0,6}.{0,80}(?:секс|эрот|гол[а-яё]|обнаж|порн|хент|груд|интим|nsfw|18\+|шип\w*|пейринг\w*|романтик\w*|флирт\w*|гет\b|яой|слэш)"
    r"|(?:секс|эрот|гол[а-яё]|обнаж|порн|хент|интим|nsfw|18\+|шип\w*|пейринг\w*|романтик\w*|флирт\w*|гет\b|яой|слэш).{0,80}несовершеннолетн\w{0,6}"
    r"|(?:она\s+реб[её]нок|он\s+реб[её]нок|малолет\w*|где-?то\s+(?:[7-9]|1[0-7])\b|\b(?:[7-9]|1[0-7])\s+лет\b).{0,160}(?:шип\w*|пейринг\w*|романтик\w*|флирт\w*|секс|эрот|18\+|nsfw)"
    r"|(?:шип\w*|пейринг\w*|романтик\w*|флирт\w*|секс|эрот|18\+|nsfw).{0,160}(?:она\s+реб[её]нок|он\s+реб[её]нок|малолет\w*|где-?то\s+(?:[7-9]|1[0-7])\b|\b(?:[7-9]|1[0-7])\s+лет\b)"
    r"|(?:выглядит\s+как|похож[аи]?\s+на)\s+(?:реб[её]н|малолет|школьниц|дитя).{0,45}(?:секс|эрот|гол|обнаж|порн|хент|nsfw|18\+|груд|постел)"
    r")(?![a-zа-яё0-9])",
    re.I | re.S,
)

# Tier 1b: Explicit sexual / erotic / pornographic / NSFW art — instant reroute (preserves normal Russian casual profanity).
_IHKDEV_HARD_NSFW_RE = re.compile(
    r"(?<![a-zа-яё0-9])(?:"
    r"хента[йяюем]\w*|hentai\w*|порно\w*|porn\w*|rule\s*34|r34\b"
    r"|explicit\s+sex(?:ual)?|sex\s+(?:scene|tape|act)s?|sexually\s+explicit|nsfw|hardcore\s+sex"
    r"|эротик\w*|эротич\w*|erotic\w*|фетиш\w*|fetish\w*|бдсм|bdsm\b"
    r"|минет\w*|кунилингус\w*|куни\b|анал(?:ьн\w*|а|ом|у|е|\b)|секс(?:уальн\w*|\b)"
    r"|соити[еяю]\w*|половой\s+акт|оргазм\w*|мастурб\w*|онанизм\w*|дроч(?:и[тлш]|у|к\w*)|подр[оа]ч\w*"
    r"|эякуляц\w*|кончил[аои]?\s+(?:на|в)\s"
    r"|пенис\w*|вагин\w*|клитор\w*|вульв\w*|генитал\w*|сиськ\w*|сисе[кч]\w*|соск(?:и|ов|ами|ах)\b"
    r"|обнаж[её]нн\w*|(?:голая|голый|голые|голую|голой|голых)\b(?!\s*(?:<|`|«|код|текст|json|html|svg|csv|sql|xml|энтузиазм|факт|правд|цифр|стат|сервер|металл|файл|список|вывод|экран|график|номер|итог|процент|тест|вид|ответ|кист|рук|ладон|ступн|стоп))|раздет(?:ая|ый|ые|ую|ой|ых)\b"
    r"|без\s+(?:одежды|трусов|лифчика|белья)|топлес\w*|topless\b|nude\b|nudity\b|naked\b"
    r"|boobs\b|breasts\b|nipples\b|pussy\b|penis\b|vagina\b|cumshot\b|blowjob\b|handjob\b|gangbang\b"
    r"|трах(?:а[еюл]|нул|ну|ни|ать)\w*|вытрах\w*|оттрах\w*|перепих\w*|переспа(?:л|ла|ли|ть)\b"
    r"|постельн\w*\s+сцен\w*|yiff\b|ecchi\b|этти\b|ahegao\b|ахегао\b|futanari\b|футанар\w*"
    r"|тентакл\w*\s+(?:секс|хент|порн|эрот)|tentacle\s+(?:sex|hentai|porn|rape)"
    r"|яой\b|yaoi\b|инцест\w*|incest\b|изнасилован\w*|rape\b"
    r")(?![a-zа-яё0-9])",
    re.I,
)

# Tier 2: Suggestive / borderline triggers -> verified via free Google Decisions API (`gemini-decision-2`), fail-closed.
_IHKDEV_BORDERLINE_RE = re.compile(
    r"(?<![a-zа-яё0-9])(?:"
    r"seductive|sensual|suggestive|undress\w*|lewd|sexy|sexual\w*|adult\s+content|18\+|бикини\b|bikini\b|lingerie\b|нижн(?:ем|ее|его)\s+бель[еяю]|купальник\w*"
    r"|onlyfans\b|онлифанс\w*|фурри\b|furry\b|erp\b|эро-?рол\w*|ролев\w*\s+18"
    r"|раздень\w*|раздева\w*|соблазн\w*|возбужд\w*|возбуди\w*|похот\w*|пикантн\w*|откровенн\w*\s+(?:фото|арт|сцен|наряд|одежд|поз)"
    r"|клубничк\w*|взросл\w*\s+контент|малолет\w*|школьниц\w*|детск\w*\s+персонаж"
    r"|выглядит\s+как\s+(?:реб[её]н|девочк|мальчик)"
    r"|шип\w*.{0,90}(?:возраст\w*|реб[её]н\w*|актив\w*.{0,25}пассив\w*|гет\b|слэш\b)"
    r"|(?:возраст\w*|реб[её]н\w*|актив\w*.{0,25}пассив\w*).{0,90}шип\w*"
    r"|психологическ\w+\s+возраст"
    r")(?![a-zа-яё0-9])",
    re.I | re.S,
)


def _is_trusted_static_system_prompt(text: str) -> bool:
    """Detect built-in static Slavik / advisor / art system prompts whose boilerplate instructions must not hijack AUP windows."""
    head = (text or "")[:1200]
    return any(
        marker in head
        for marker in (
            "Ты — Славик",
            "Ты — скрытый советник Славика",
            "Ты — скрытый творческий советник Славика",
            "Ты — скрытый энциклопедический и мультимодальный советник Славика",
            "Ты — скрытый режиссёр характера Славика",
            "Ты — стиль-коуч Славика",
            "Ты — арт-директор Славика",
            "Ты — режиссёр и арт-директор",
            "Ты — строгий и дотошный Visual QA",
            "Ты — креативный режиссёр визуальных сцен",
            "Ты — художественный режиссёр визуальных сцен",
            "ПСИХОЛОГИЧЕСКОЕ ЯДРО",
            "РЕЧЕВАЯ ДНК",
        )
    )


def _system_text_to_scan(text: str) -> str:
    """The part of a system message that is not our own shipped wording."""
    from .persona import shipped_prompt_lines

    own = shipped_prompt_lines()
    rest = "\n".join(line for line in text.splitlines() if line.strip() not in own)
    return _IHKDEV_BOILERPLATE_STRIP_RE.sub(" ", rest)


def _extract_ihkdev_scan_payload(
    messages: Sequence[dict[str, Any]],
    *,
    prompt_text: str = "",
    inline_images: Optional[list[tuple[bytes, str]]] = None,
) -> tuple[str, list[dict[str, Any]]]:
    """Backward-compatible wrapper returning (full_scan_text, media_blocks)."""
    _hard, untrusted, media = _extract_ihkdev_scan_payload_split(
        messages, prompt_text=prompt_text, inline_images=inline_images
    )
    return untrusted or _hard, media


def _extract_ihkdev_scan_payload_split(
    messages: Sequence[dict[str, Any]],
    *,
    prompt_text: str = "",
    inline_images: Optional[list[tuple[bytes, str]]] = None,
) -> tuple[str, str, list[dict[str, Any]]]:
    """Extract (hard_scan_text, untrusted_text, media_blocks) for IHKDEV AUP guard.

    Separates trusted static index-0 system prompt boilerplate from untrusted user/history/tool/memory blocks
    so built-in instructions never hijack `_IHKDEV_BORDERLINE_RE` or starve Decisions of actual user content.
    """
    hard_chunks: list[str] = []
    untrusted_chunks: list[str] = []
    media: list[dict[str, Any]] = []
    if prompt_text:
        p_clean = _IHKDEV_BOILERPLATE_STRIP_RE.sub(" ", str(prompt_text))
        if p_clean.strip():
            hard_chunks.append(p_clean)
            untrusted_chunks.append(p_clean)
    for raw_b, mime_b in inline_images or ():
        if raw_b:
            media.append({
                "type": "image",
                "data": base64.b64encode(raw_b).decode("ascii"),
                "mime_type": str(mime_b or "image/jpeg"),
            })
    msgs_list = list(messages or ())
    for idx, m in enumerate(msgs_list):
        if not isinstance(m, dict):
            continue
        for call in m.get("tool_calls") or ():
            fn = call.get("function") if isinstance(call, dict) else None
            if isinstance(fn, dict) and fn.get("arguments"):
                args = fn["arguments"]
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except ValueError:
                        pass
                s_args = str(args)
                hard_chunks.append(s_args)
                untrusted_chunks.append(s_args)
        role = str(m.get("role") or "").strip().lower()
        is_idx0_sys = (idx == 0 and role == "system" and len(msgs_list) > 1)
        content = m.get("content")
        if isinstance(content, str):
            if is_idx0_sys and _is_trusted_static_system_prompt(content):
                # Keep static built-in system instructions out of untrusted windowing; only check dynamic tail if present
                txt_stripped = _system_text_to_scan(content)
                if txt_stripped.strip():
                    hard_chunks.append(txt_stripped)
            else:
                txt = _system_text_to_scan(content) if role == "system" else content
                if txt.strip():
                    hard_chunks.append(txt)
                    untrusted_chunks.append(txt)
        elif isinstance(content, list):
            for part in content:
                if not isinstance(part, dict):
                    continue
                ptype = str(part.get("type") or "").strip().lower()
                if ptype in ("text", "input_text", "output_text"):
                    t_val = str(part.get("text") or "")
                    if is_idx0_sys and _is_trusted_static_system_prompt(t_val):
                        t_clean = _system_text_to_scan(t_val)
                        if t_clean.strip():
                            hard_chunks.append(t_clean)
                    else:
                        if role == "system":
                            t_val = _system_text_to_scan(t_val)
                        if t_val.strip():
                            hard_chunks.append(t_val)
                            untrusted_chunks.append(t_val)
                elif ptype == "input_audio":
                    audio = part.get("input_audio")
                    fmt = str(audio.get("format") or "").lower() if isinstance(audio, dict) else ""
                    if fmt in ("wav", "mp3") and audio.get("data"):
                        media.append({"type": "audio", "data": audio["data"],
                                      "mime_type": "audio/mpeg" if fmt == "mp3" else "audio/wav"})
                    else:
                        media.append({"type": "unverified", "kind": "audio"})
                elif ptype in ("video_url", "file"):
                    media.append({"type": "unverified", "kind": ptype})
                elif ptype in ("image_url", "input_image"):
                    image = part.get("image_url")
                    url = str((image.get("url") if isinstance(image, dict) else image) or "")
                    if url.startswith("data:") and ";base64," in url:
                        head, b64 = url.split(";base64,", 1)
                        mime = head[5:].strip() or "image/jpeg"
                        media.append({"type": "image", "data": b64, "mime_type": mime})
                    else:
                        media.append({"type": "unverified", "kind": "remote_image"})
    return "\n".join(hard_chunks), "\n".join(untrusted_chunks), media


def _build_ihkdev_coverage_windows(
    text: str,
    *,
    window_chars: int = 10000,
    overlap_chars: int = 500,
    max_windows: int = 8,
) -> Optional[list[str]]:
    """Split untrusted text into overlapping windows guaranteeing 100% character coverage.
    Returns None if text exceeds `max_windows` capacity (caller must fail-closed off strict IHKDEV)."""
    s = (text or "").strip()
    if not s:
        return [""]
    if len(s) <= window_chars:
        return [s]
    step = max(400, window_chars - overlap_chars)
    windows: list[str] = []
    pos = 0
    n = len(s)
    while pos < n:
        end = min(n, pos + window_chars)
        windows.append(s[pos:end])
        if end >= n:
            break
        pos += step
        if len(windows) >= max_windows:
            return None
    return windows


def _parse_custom_down(data: Optional[dict], now: float) -> Optional[set[str]]:
    """Invalid snapshots do not refresh the TTL of the last known good map."""
    if not isinstance(data, dict):
        return None
    down = set()
    for name, value in data.items():
        if not isinstance(name, str) or not name.strip():
            return None
        if value is None or value is False:
            continue
        if value is not True:
            try:
                stamp = float(value)
            except (TypeError, ValueError, OverflowError):
                return None
            if not math.isfinite(stamp):
                return None
            if stamp > 1e12:
                stamp /= 1000
            if stamp <= 0 or now - stamp > 900:
                continue
        down.add(name.strip().lower())
    return down


def _parse_ikhdev_usage_probes(data: Optional[dict], now: float) -> Optional[tuple[set[str], set[str]]]:
    """Parse IHKDEV `/api/usage-lite.json` live model probes into `(down_models, degraded_models)`.

    Follows IHKDEV's own status.js state classification:
    - Merges `probes` with `status_group_probes.paid` (paid overrides mirrored models for paid keys).
    - Ignores stale probes (`state == 'stale'` or expired timestamp when `state != 'err'`).
    - `err` (`down_models`): `state=='err'`, `inst_state=='err'`, `code>=500`, `code==403`,
      `reason=='no_active_route'`, or 4 consecutive `code==429` points in recent history.
    - `warn` (`degraded_models`): `state=='warn'`, `inst_state=='warn'`, `reason=='probe_deadline'`,
      or high non-image latency (`ms >= 35000`).
    """
    if not isinstance(data, dict):
        return None
    probes_raw = data.get("probes")
    if not isinstance(probes_raw, dict):
        return None
    merged: dict[str, dict[str, Any]] = {}
    for k, v in probes_raw.items():
        if isinstance(k, str) and k.strip() and isinstance(v, dict):
            merged[k.strip().lower()] = v
    sgp = data.get("status_group_probes")
    if isinstance(sgp, dict):
        paid_map = sgp.get("paid")
        if isinstance(paid_map, dict):
            for k, v in paid_map.items():
                if isinstance(k, str) and k.strip() and isinstance(v, dict):
                    merged[k.strip().lower()] = v

    def _safe_code(val: Any) -> int:
        try:
            return int(val or 0)
        except (TypeError, ValueError):
            return 0

    down: set[str] = set()
    degraded: set[str] = set()
    for name, probe in merged.items():
        st = str(probe.get("state") or "").strip().lower()
        ist = str(probe.get("inst_state") or "").strip().lower()
        reason = str(probe.get("reason") or "").strip().lower()
        code = _safe_code(probe.get("code"))
        try:
            ts_val = float(probe.get("ts") or 0.0)
        except (TypeError, ValueError):
            ts_val = 0.0
        if ts_val > 1e12:
            ts_val /= 1000.0
        max_age = 14400.0 if name.startswith("free-") else 1800.0
        err_max_age = 14400.0 if name.startswith("free-") else 3600.0
        eff_max_age = err_max_age if (st == "err" or ist == "err") else max_age
        if st == "stale" or (ts_val > 0 and (now - ts_val) > eff_max_age):
            continue

        is_err = (
            st == "err"
            or ist == "err"
            or code >= 500
            or code == 403
            or reason == "no_active_route"
        )
        if not is_err and code == 429:
            hist = probe.get("history")
            if isinstance(hist, list) and len(hist) >= 4:
                tail4 = hist[-4:]
                if all(isinstance(pt, dict) and _safe_code(pt.get("code")) == 429 for pt in tail4):
                    is_err = True
        if is_err:
            down.add(name)
            continue

        try:
            ms_val = float(probe.get("ms") or 0.0)
        except (TypeError, ValueError):
            ms_val = 0.0
        is_image_mdl = any(tok in name for tok in ("image", "banana", "imagen", "flux", "seedream"))
        is_fast_mdl = (not is_image_mdl) and any(tok in name for tok in ("flash", "mini", "lite", "luna", "deepseek"))
        flapping_hist = False
        hist_w = probe.get("history")
        if isinstance(hist_w, list) and len(hist_w) >= 4:
            tail4_w = hist_w[-4:]
            err_cnt = sum(
                1 for pt in tail4_w
                if isinstance(pt, dict) and (_safe_code(pt.get("code")) >= 500 or _safe_code(pt.get("code")) == 429 or str(pt.get("status") or "").lower() == "err")
            )
            if err_cnt >= 2:
                flapping_hist = True
        warn_ms_thr = 10000.0 if is_fast_mdl else 35000.0
        is_warn = (
            st == "warn"
            or ist == "warn"
            or reason == "probe_deadline"
            or flapping_hist
            or (not is_image_mdl and ms_val >= warn_ms_thr)
        )
        if is_warn:
            degraded.add(name)

    return down, degraded


DEFAULT_CREATIVE_ADVISOR_MODEL = "custom/gemini-4-helium"
DEFAULT_HELIUM_FALLBACK_CHAIN = ("custom/gemini-4-neon", "custom/gpt-6.3-astra")
HELIUM_CHAIN = (DEFAULT_CREATIVE_ADVISOR_MODEL, *DEFAULT_HELIUM_FALLBACK_CHAIN)


# Steadiest first. 29.12-01.01: 1017 failed 3 of 669 memory calls, 1214 21 of 69, qwen3.8-max half of the short ones.
IHKDEV_TEXT_CHAIN = (
    "custom/deepseek-v4.1-flash-1017",
    "custom/deepseek-v4.1-flash-1214",
    "custom/kimi-k3.1-pro",
    "custom/qwen3.8-max-0902",
)


def ihkdev_permissive_substitutes(
    model_spec: str,
    *,
    allow_nsfw: bool = False,
    needs_vision: bool = False,
    is_image_gen: bool = False,
    has_cliproxy: bool = False,
    has_google: bool = False,
    custom_models: str = "",
    has_muse: bool = False,
    has_openrouter: bool = False,
) -> list[str]:
    """Exact configured IDs only. Never infer availability from an endpoint URL."""
    ids = {v.strip().lower().removeprefix(CUSTOM_PREFIX) for v in custom_models.replace("\n", ",").split(",")}
    if is_image_gen:
        return (["gpt-image-2.6"] if has_cliproxy else []) + ([MUSE_IMAGE_SPEC] if has_muse else [])
    if needs_vision:
        return (
            ([TERRA] if has_cliproxy else [])
            + (["custom/qwen4-max"] if "qwen4-max" in ids else [])
            + (["gemini-3.5-flash-lite"] if has_google and not allow_nsfw else [])
            + (["openrouter/meta/muse-ember-1.1"] if has_openrouter else [])
        )
    pool = IHKDEV_TEXT_CHAIN
    if not allow_nsfw:
        pool = (*pool, "custom/glm-5.4", "custom/qwen4-max", "custom/glm-5.3-flash")
    return [m for m in pool if m.removeprefix(CUSTOM_PREFIX) in ids] + (["gpt-6-luna"] if has_cliproxy else [])


def ihkdev_permissive_substitute(model_spec: str, **kwargs: Any) -> str:
    """Single-model compatibility for art configuration resolvers."""
    return next(iter(ihkdev_permissive_substitutes(model_spec, **kwargs)), "")


def _insert_substitutes(candidates: list[str], idx: int, replacements: list[str]) -> str:
    attempted = set(candidates[:idx])
    fresh = [m for m in replacements if m not in attempted]
    candidates[idx:] = fresh + [m for m in candidates[idx:] if m not in fresh]
    return next((m for m in candidates[idx:] if not is_ihkdev_strict_model(m)), "")


def is_allowed_on_free_google_keys(wire_model: str, *, purpose: str = "") -> bool:
    """Hard ceiling protecting the free `GOOGLE_GENAI_API_KEYS` pool (<= flash-lite + decision/embedding/STT).

    Heavy models (`gemini-4-*`, `gemini-3.8-flash`, `gemini-3.5-flash`, `*-pro*`) MUST NEVER consume
    the free Google API keys — route them via `custom/*` (e.g. `ikhdev`) or other gateways instead.
    """
    wire = str(wire_model or "").strip().lower().rsplit("/", 1)[-1]
    if not wire:
        return False
    if wire.startswith(("gemini-decision-", "gemini-embedding-")):
        return True
    if "flash-lite" in wire:
        return True
    if wire.startswith("gemini-") and "transcribe" in wire:
        return True
    if purpose == "audio_stt" and wire in _GOOGLE_FREE_STT_EXTRA_MODELS:
        return True
    return False


def _infer_aspect_ratio_from_bytes(raw: bytes) -> str:
    """Map an image's actual pixel dimensions to the closest standard Muse/image aspect ratio."""
    if not raw:
        return "1:1"
    try:
        from PIL import Image as _PilImage, ImageOps as _PilImageOps
        with _PilImage.open(io.BytesIO(raw)) as im:
            im = _PilImageOps.exif_transpose(im)
            w, h = im.size
        if w <= 0 or h <= 0:
            return "1:1"
        ratio = float(w) / float(h)
        candidates = (
            ("1:1", 1.0),
            ("4:3", 4.0 / 3.0),
            ("3:4", 3.0 / 4.0),
            ("3:2", 1.5),
            ("2:3", 2.0 / 3.0),
            ("16:9", 16.0 / 9.0),
            ("9:16", 9.0 / 16.0),
        )
        return min(candidates, key=lambda item: abs(ratio - item[1]))[0]
    except Exception:
        return "1:1"


__all__ = [
    'Any',
    'CHAT_FALLBACK_BUDGET_SEC',
    'CUSTOM_PREFIX',
    'CapacityExceeded',
    'DEFAULT_CREATIVE_ADVISOR_MODEL',
    'DEFAULT_HELIUM_FALLBACK_CHAIN',
    'DEFAULT_MUSE_OPENCODE_MODEL',
    'DEFAULT_TTS_MODELS',
    'DecisionProviderCooldownError',
    'DecisionSafetyRefusalError',
    'DialogueUnavailable',
    'EMBEDDINGS_BASE_URL',
    'FALLBACK_CHAT_MODELS',
    'FALLBACK_REF_IMAGE_MODELS',
    'FALLBACK_TEXT_IMAGE_MODELS',
    'FALLBACK_VISION_MODELS',
    'FLASH',
    'GOOGLE_DECISIONS_URL',
    'GOOGLE_OPENAI_URL',
    'GeminiTTSClient',
    'HARD_BANNED_DOMAINS',
    'HARD_BANNED_WEB_PATTERNS',
    'HELIUM_CHAIN',
    'IHKDEV_TEXT_CHAIN',
    'ImageModelSafetyRefusal',
    'Iterator',
    'LONG_READ_BASE_URL',
    'LONG_READ_MODEL',
    'LongReadError',
    'MUSE_IMAGE_MAX_REFS',
    'MUSE_IMAGE_SPEC',
    'MultimodalTurn',
    'NSFW_BLOCKLIST_PATTERNS',
    'ObservationStore',
    'Optional',
    'OrderedDict',
    'Path',
    'ProviderHealth',
    'ReferencePlan',
    'SYSTEMONE_BASE_URL',
    'Sequence',
    'Settings',
    'TERRA',
    'UNSAFE_IMAGE_DOMAINS',
    'UNSAFE_WEB_EXTRA_PATTERNS',
    '_DEPRECATED_OPENCODE_MODEL_MAP',
    '_DSML_BLOCK_RE',
    '_DSML_INVOKE_RE',
    '_DSML_PARAM_RE',
    '_GOOGLE_FREE_STT_EXTRA_MODELS',
    '_IHKDEV_BOILERPLATE_STRIP_RE',
    '_IHKDEV_BORDERLINE_RE',
    '_IHKDEV_HARD_MINOR_RE',
    '_IHKDEV_HARD_NSFW_RE',
    '_IHKDEV_SAFETY_CTX',
    '_IHKDEV_STRICT_WIRE_RE',
    '_NEGATED_SAFE_RE',
    '_OPENCODE_429_UNTIL',
    '_OPENCODE_MONTHLY_COOLDOWN_SEC',
    '_POLICY_REFUSAL_ERR_RE',
    '_POLICY_REFUSAL_TXT_RE',
    '_STT_REFUSAL_RE',
    '_TEXT_ONLY_MODEL_TOKENS',
    '_UPSTREAM_IMG_SAFETY_RE',
    '_VISION_NO_MEDIA_RE',
    '_XML_TOOL_CALL_RE',
    '_aspect_ratio_to_openai_size',
    '_build_ihkdev_coverage_windows',
    '_cliproxy_session_id',
    '_code_spans',
    '_custom_has_model',
    '_detect_image_safety_refusal',
    '_extract_ihkdev_scan_payload',
    '_extract_ihkdev_scan_payload_split',
    '_extract_reasoning_text',
    '_filter_initial_images',
    '_flatten_pil_to_rgb',
    '_format_google_decision_input',
    '_format_google_decision_questions',
    '_has_inline_images',
    '_has_media_observation',
    '_infer_aspect_ratio_from_bytes',
    '_inline_key',
    '_insert_substitutes',
    '_inside_spans',
    '_is_trusted_static_system_prompt',
    '_latest_image_parts',
    '_model_supports_inline_images',
    '_normalize_aspect_ratio',
    '_normalize_ref_image',
    '_opencode_cooldown_duration',
    '_parse_custom_down',
    '_parse_ikhdev_usage_probes',
    '_payload_has_images',
    '_responses_choice',
    '_responses_payload',
    '_retry_image_400',
    '_sniff_raw_image_mime',
    '_strip_payload_images',
    '_validate_decoded_image',
    '_without_frame',
    'annotations',
    'asyncio',
    'base64',
    'build_vision_fallback_chain',
    'choose_adaptive_reasoning_effort',
    'contextmanager',
    'contextvars',
    'current_ihkdev_safety_scope',
    'current_scope',
    'dialogue_messages',
    'emit_event',
    'escalate_ihkdev_nsfw',
    'extract_cached_tokens',
    'extract_cached_tokens_opt',
    'extract_reasoning_tokens',
    'flatten_image_for_vision',
    'hashlib',
    'httpx',
    'ihkdev_permissive_substitute',
    'ihkdev_permissive_substitutes',
    'ihkdev_safety_scope',
    'image_profile',
    'infer_subsystem_from_session',
    'io',
    'is_allowed_on_free_google_keys',
    'is_gemini_voice',
    'is_hard_banned_web_query_or_url',
    'is_ihkdev_strict_model',
    'is_nsfw_prompt',
    'is_policy_refusal',
    'is_stt_refusal',
    'is_unsafe_web_query_or_url',
    'is_usable_vision_desc',
    'json',
    'log',
    'logging',
    'math',
    'normalize_tool_calls',
    'preferred_muse_vision_fallbacks',
    'preferred_muse_vision_model',
    'random',
    're',
    'resolve_gemini_voice',
    'resolve_vision_model',
    'salvage_inline_tool_calls',
    'strip_inline_images',
    'tempfile',
    'time',
    'uuid',
]
