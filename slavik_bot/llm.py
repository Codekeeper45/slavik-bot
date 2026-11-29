from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import re
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Optional

import httpx

from .config import Settings

log = logging.getLogger("slavik.llm")

FALLBACK_CHAT_MODELS = (
    "opencode-go/deepseek-v4.1-flash",
    "opencode-go/glm-5.3-flash",
    "opencode-go/gpt-6-luna",
    "gpt-6.2-sol",
    "gpt-6-luna",
    "grok-4.6",
)

NSFW_BLOCKLIST_PATTERNS = [
    r"\b(nsfw|nude|naked|hentai|porn|erotic|sex|explicit|genital|nipple|topless|lingerie|fetish|bdsm|gore|bloodbath)\b",
    r"(порно|голая|голый|обнажен|обнажён|эротик|секс|хентай|фетиш|интимн|раздет|генитал|сиськ|член|пизд|расчлен)",
]
SAFE_ART_SUFFIX = (
    " Style guidelines: clean, expressive, safe-for-work illustration suitable for a public group chat. "
    "Strictly NO nudity, NO sexualized poses, NO suggestive clothing, NO fetish content, NO gore."
)


CHAT_FALLBACK_BUDGET_SEC = 150.0


def is_nsfw_prompt(text: str) -> bool:
    low = (text or "").lower()
    return any(re.search(pat, low, re.IGNORECASE) for pat in NSFW_BLOCKLIST_PATTERNS)


def extract_cached_tokens(usage: dict[str, Any]) -> int:
    """Cached prompt tokens across OpenAI / OpenCode Go / DeepSeek / Anthropic-via-proxy usage shapes."""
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
        try:
            if v:
                return int(v)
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


def salvage_inline_tool_calls(content: str) -> tuple[str, list[dict[str, Any]]]:
    """Recover raw DSML / <tool_call> blocks emitted into text content when upstream parser misses them."""
    if not content:
        return "", []
    found: list[dict[str, Any]] = []
    cleaned = content

    if "DSML" in content:
        for m_inv in _DSML_INVOKE_RE.finditer(content):
            fn_name = m_inv.group(1).strip()
            body = m_inv.group(2)
            args_dict: dict[str, Any] = {}
            for m_p in _DSML_PARAM_RE.finditer(body):
                pname = m_p.group(1).strip()
                pval_raw = m_p.group(2)
                # Try JSON decode for lists/ints/bools unless string="true"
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
        cleaned = _DSML_BLOCK_RE.sub("", cleaned)
        cleaned = re.sub(r"</?[|｜]DSML[|｜][^>]*>", "", cleaned, flags=re.I)

    if not found and ("<tool_call>" in content or "<function_call>" in content):
        for m_tc in _XML_TOOL_CALL_RE.finditer(content):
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
        cleaned = _XML_TOOL_CALL_RE.sub("", cleaned)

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


class LLMClient:
    def __init__(self, settings: Settings):
        self.settings = settings
        self._http = httpx.AsyncClient(timeout=httpx.Timeout(120.0, connect=15.0))
        self._default_opencode_session = "ses_slavik_" + uuid.uuid4().hex[:12]

    async def close(self) -> None:
        await self._http.aclose()

    def _cliproxy_headers(self) -> dict[str, str]:
        h = {"Content-Type": "application/json"}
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

    def _resolve_endpoint(self, model_spec: str, session_key: str = "") -> tuple[str, dict[str, str], str]:
        if model_spec.startswith("opencode-go/") and self.settings.opencode_go_api_key:
            return (
                self.settings.opencode_go_base_url,
                self._opencode_headers(session_key),
                model_spec.split("/", 1)[1],
            )
        return (
            self.settings.cliproxy_base_url,
            self._cliproxy_headers(),
            model_spec,
        )

    async def list_models(self) -> list[str]:
        found: list[str] = []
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
            return list(FALLBACK_CHAT_MODELS) + [self.settings.default_image_model]
        # Preserve OpenCode Go models at the top for convenience
        og = sorted({x for x in found if x.startswith("opencode-go/")})
        cp = sorted({x for x in found if not x.startswith("opencode-go/")})
        return og + cp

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
    ) -> dict[str, Any]:
        primary = model or self.settings.default_chat_model
        candidates = [primary] + [m for m in FALLBACK_CHAT_MODELS if m != primary]
        last_err: Optional[Exception] = None
        started = time.monotonic()

        for idx, mdl_spec in enumerate(candidates):
            # Never let a fallback cascade hold a chat lock for many minutes
            if idx > 0 and time.monotonic() - started > CHAT_FALLBACK_BUDGET_SEC:
                log.warning("LLM fallback budget exhausted after %d candidates", idx)
                break
            base_url, headers, wire_model = self._resolve_endpoint(mdl_spec, session_key=session_key)
            payload: dict[str, Any] = {
                "model": wire_model,
                "messages": messages,
                "temperature": temperature,
                "max_tokens": max_tokens,
            }
            if tools:
                payload["tools"] = tools
                payload["tool_choice"] = tool_choice
            if reasoning_effort and reasoning_effort not in ("off", "none", ""):
                payload["reasoning_effort"] = reasoning_effort

            t0 = time.monotonic()
            try:
                r = await self._http.post(f"{base_url}/chat/completions", headers=headers, json=payload)
                if r.status_code == 400 and "reasoning_effort" in payload:
                    payload.pop("reasoning_effort", None)
                    r = await self._http.post(f"{base_url}/chat/completions", headers=headers, json=payload)
                if r.status_code >= 400:
                    # Any upstream error (incl. 401/404 "model not found"/500) -> next candidate instead of
                    # aborting the whole fallback chain.
                    log.warning("Model %s unavailable (%s: %s), trying fallback...", mdl_spec, r.status_code, r.text[:160])
                    last_err = httpx.HTTPStatusError(f"{r.status_code} on {mdl_spec}", request=r.request, response=r)
                    continue
                try:
                    data = r.json()
                except ValueError as e:
                    log.warning("Model %s returned non-JSON body (%s), trying fallback...", mdl_spec, r.text[:120])
                    last_err = e
                    continue
                if not isinstance(data, dict) or data.get("error"):
                    log.warning("Model %s returned error payload: %s", mdl_spec, str(data)[:160])
                    last_err = RuntimeError(f"error payload from {mdl_spec}")
                    continue
                latency_ms = int((time.monotonic() - t0) * 1000)
                choice = (data.get("choices") or [{}])[0] or {}
                msg = choice.get("message") or {}
                content = msg.get("content")
                if isinstance(content, list):  # some proxies return content parts
                    content = "".join(
                        str(p.get("text") or "") for p in content if isinstance(p, dict) and p.get("type") in ("text", "output_text")
                    )
                content = content if isinstance(content, str) else ""
                tool_calls = normalize_tool_calls(msg.get("tool_calls"))
                if tools and tool_choice != "none" and not tool_calls and ("DSML" in content or "<tool_call>" in content or "<function_call>" in content):
                    salvaged_txt, salvaged_calls = salvage_inline_tool_calls(content)
                    if salvaged_calls:
                        log.info("Salvaged %d inline DSML/XML tool_calls from %s", len(salvaged_calls), mdl_spec)
                        content = salvaged_txt
                        tool_calls = salvaged_calls
                if not content.strip() and not tool_calls:
                    log.warning("Model %s returned an empty answer (finish=%s), trying fallback...", mdl_spec, choice.get("finish_reason"))
                    last_err = RuntimeError(f"empty answer from {mdl_spec}")
                    continue
                usage = data.get("usage") or {}
                return {
                    "content": content,
                    "tool_calls": tool_calls,
                    "raw_message": {"role": "assistant", "content": content, **({"tool_calls": tool_calls} if tool_calls else {})},
                    "model": mdl_spec,
                    "prompt_tokens": int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0),
                    "cached_tokens": extract_cached_tokens(usage),
                    "completion_tokens": int(usage.get("completion_tokens") or usage.get("output_tokens") or 0),
                    "latency_ms": latency_ms,
                    "finish_reason": choice.get("finish_reason") or "",
                }
            except (httpx.TimeoutException, httpx.TransportError) as e:
                log.warning("Model %s transport error (%s), trying fallback...", mdl_spec, type(e).__name__)
                last_err = e
                continue

        raise last_err or RuntimeError("Все модели сейчас недоступны")

    async def vision_describe(
        self,
        image_bytes: bytes,
        mime_type: str = "image/jpeg",
        prompt: str = "Кратко и точно опиши на русском, что изображено на картинке (1–2 предложения, только суть).",
        model: Optional[str] = None,
    ) -> str:
        mdl = model or self.settings.default_aux_model
        b64 = base64.b64encode(image_bytes).decode("ascii")
        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": f"data:{mime_type};base64,{b64}"}},
                ],
            }
        ]
        res = await self.chat_complete(
            messages, model=mdl, temperature=0.2, reasoning_effort="none", max_tokens=220, session_key="vision"
        )
        return (res.get("content") or "").strip()

    async def transcribe_audio(
        self, audio_bytes: bytes, mime_type: str = "audio/ogg", model: Optional[str] = None
    ) -> str:
        mdl = model or self.settings.default_audio_model
        b64 = base64.b64encode(audio_bytes).decode("ascii")
        fmt = "ogg" if "ogg" in mime_type else ("mp3" if "mp3" in mime_type else "wav")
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
            res = await self.chat_complete(
                messages, model=mdl, temperature=0.1, reasoning_effort="none", max_tokens=400, session_key="audio"
            )
            return (res.get("content") or "").strip()
        except Exception as e:
            log.warning("Audio transcription via %s failed: %s", mdl, e)
            return ""

    async def generate_image(
        self,
        prompt: str,
        ref_images: Optional[list[tuple[bytes, str]]] = None,
        model: Optional[str] = None,
    ) -> tuple[bytes, str]:
        if is_nsfw_prompt(prompt):
            raise ValueError("NSFW/неприемлемый контент для публичного чата заблокирован фильтром")

        mdl = model or self.settings.default_image_model
        safe_prompt = prompt.strip() + SAFE_ART_SUFFIX

        if ref_images and "gemini" in mdl:
            content: list[dict[str, Any]] = [{"type": "text", "text": safe_prompt}]
            for raw_bytes, mime in ref_images[:4]:
                b64 = base64.b64encode(raw_bytes).decode("ascii")
                content.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}})
            body = {"model": mdl, "messages": [{"role": "user", "content": content}], "modalities": ["image", "text"]}
            r = await self._http.post(
                f"{self.settings.cliproxy_base_url}/chat/completions",
                headers=self._cliproxy_headers(),
                json=body,
                timeout=httpx.Timeout(180.0, connect=15.0),
            )
            if r.is_success:
                parsed = await self._extract_chat_image(r.json())
                if parsed:
                    return parsed

        if ref_images and "gpt-image" in mdl:
            try:
                files = []
                for idx, (raw_bytes, mime) in enumerate(ref_images[:4]):
                    ext = "png" if "png" in mime else "jpg"
                    files.append(("image[]", (f"ref_{idx}.{ext}", raw_bytes, mime)))
                hdr_auth = {"Authorization": f"Bearer {self.settings.cliproxy_api_key}"} if self.settings.cliproxy_api_key else {}
                r_ed = await self._http.post(
                    f"{self.settings.cliproxy_base_url}/images/edits",
                    headers=hdr_auth,
                    data={"model": mdl, "prompt": safe_prompt, "n": "1"},
                    files=files,
                    timeout=httpx.Timeout(180.0, connect=15.0),
                )
                if r_ed.is_success:
                    out = await self._extract_images_api(r_ed.json())
                    if out:
                        return out
            except Exception as e:
                log.warning("/images/edits failed on %s, enriching prompt via vision: %s", mdl, e)

            ref_descs = []
            for idx, (raw_bytes, mime) in enumerate(ref_images[:3], 1):
                try:
                    d = await self.vision_describe(
                        raw_bytes, mime_type=mime,
                        prompt="Describe the exact visual appearance of the character/person in this avatar (hair, clothes, accessories, style, colors) in 2 concise English sentences.",
                    )
                    if d:
                        ref_descs.append(f"Character {idx} appearance: {d}")
                except Exception:
                    pass
            if ref_descs:
                safe_prompt = safe_prompt + "\nReference appearances:\n" + "\n".join(ref_descs)

        for imdl in [mdl] + [m for m in ("gpt-image-2.6", "gpt-image-2", "gpt-image-1.5") if m != mdl]:
            try:
                r2 = await self._http.post(
                    f"{self.settings.cliproxy_base_url}/images/generations",
                    headers=self._cliproxy_headers(),
                    json={"model": imdl, "prompt": safe_prompt, "n": 1},
                    timeout=httpx.Timeout(180.0, connect=15.0),
                )
                if r2.is_success:
                    out = await self._extract_images_api(r2.json())
                    if out:
                        return out
            except Exception as e:
                log.warning("Image gen via %s failed: %s", imdl, e)
                continue

        raise RuntimeError("Не удалось сгенерировать изображение ни через одну доступную модель")

    async def _extract_chat_image(self, res: dict[str, Any]) -> Optional[tuple[bytes, str]]:
        msg = ((res.get("choices") or [{}])[0]).get("message") or {}
        for item in msg.get("images") or []:
            url = ((item.get("image_url") or {}).get("url") or item.get("url") or "")
            m = re.fullmatch(r"data:([^;,]+);base64,(.+)", url, flags=re.S)
            if m:
                return base64.b64decode(m.group(2)), m.group(1)
            if url.startswith(("http://", "https://")):
                ir = await self._http.get(url, timeout=60.0)
                ir.raise_for_status()
                return ir.content, ir.headers.get("content-type", "image/png").split(";")[0]
        text = msg.get("content")
        if isinstance(text, str):
            m = re.search(r"data:([^;,\s]+);base64,([A-Za-z0-9+/=]+)", text)
            if m:
                return base64.b64decode(m.group(2)), m.group(1)
        return None

    async def _extract_images_api(self, res: dict[str, Any]) -> Optional[tuple[bytes, str]]:
        d0 = (res.get("data") or [{}])[0]
        if d0.get("b64_json"):
            return base64.b64decode(d0["b64_json"]), "image/png"
        if d0.get("url"):
            ir = await self._http.get(d0["url"], timeout=60.0)
            ir.raise_for_status()
            return ir.content, ir.headers.get("content-type", "image/png").split(";")[0]
        return None

    async def synthesize_voice_ogg(
        self,
        text: str,
        provider: Optional[str] = None,
        voice: Optional[str] = None,
    ) -> bytes:
        clean = re.sub(r"[*_`~|]+", " ", (text or "")).strip()
        if not clean:
            raise ValueError("Пустой текст для озвучки")
        clean = clean[:900]
        prov = (provider or self.settings.default_tts_provider or "edge").lower()
        vc = voice or self.settings.default_tts_voice

        raw_audio: Optional[bytes] = None
        ext = "mp3"

        if prov == "fish" and self.settings.fish_audio_api_key:
            try:
                body: dict[str, Any] = {"text": clean, "format": "mp3"}
                if vc and not vc.startswith("ru-RU-"):
                    body["reference_id"] = vc
                r = await self._http.post(
                    "https://api.fish.audio/v1/tts",
                    headers={
                        "Authorization": f"Bearer {self.settings.fish_audio_api_key}",
                        "Content-Type": "application/json",
                    },
                    json=body,
                    timeout=45.0,
                )
                r.raise_for_status()
                raw_audio = r.content
                ext = "mp3"
            except Exception as e:
                log.warning("Fish TTS failed, falling back to edge-tts: %s", e)

        elif prov == "grok":
            try:
                r = await self._http.post(
                    f"{self.settings.cliproxy_base_url}/audio/speech",
                    headers=self._cliproxy_headers(),
                    json={"model": "grok-voice-tts-1.0", "input": clean, "voice": vc or "leo", "response_format": "mp3"},
                    timeout=45.0,
                )
                r.raise_for_status()
                raw_audio = r.content
                ext = "mp3"
            except Exception as e:
                log.warning("Grok TTS failed, falling back to edge-tts: %s", e)

        if raw_audio is None:
            import edge_tts
            primary_voice = vc if (vc and vc.startswith("ru-")) else "ru-RU-DmitryNeural"
            attempts = [
                (primary_voice, {}),
                ("ru-RU-DmitryNeural", {}),
                ("ru-RU-SvetlanaNeural", {}),
                ("kk-KZ-DauletNeural", {}),
            ]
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
                        break
                except Exception as ee:
                    last_err = ee
                    log.warning("edge-tts voice %s failed: %s", ev, ee)
            if not raw_audio:
                raise RuntimeError(f"TTS недоступен: {last_err}")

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
