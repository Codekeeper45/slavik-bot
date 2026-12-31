"""LLMClient layer: LLMEmbeddings (extracted from llm.py in v40.5 W3)."""
from __future__ import annotations

from .llm_base import (
    Any,
    EMBEDDINGS_BASE_URL,
    Optional,
    httpx,
    log,
    time,
)
from .llm_core import LLMCore


class LLMEmbeddings(LLMCore):
    def has_google_embeddings(self) -> bool:
        return self.has_google_keys_for("gemini-embedding-2")

    def has_embeddings_available(self) -> bool:
        if self.has_google_embeddings():
            return True
        return bool(self.settings.opencode_go_api_key and not self.is_opencode_go_cooled())

    async def _embed_texts_google(
        self,
        clean_in: list[str],
        *,
        dimensions: int = 768,
        timeout: float = 25.0,
    ) -> list[list[float]]:
        """Direct batch embeddings via official Google GenAI `gemini-embedding-2` (768d Matryoshka, Free Tier key pool)."""
        wire = "gemini-embedding-2"
        keys = tuple(str(k).strip() for k in (self.settings.google_genai_api_keys or ()) if str(k).strip())
        if not clean_in or not keys:
            return []
        t0_g = time.monotonic()
        out_vecs: list[list[float]] = []
        # Google batchEmbedContents accepts up to 100 requests per call
        for chunk_start in range(0, len(clean_in), 100):
            chunk = clean_in[chunk_start : chunk_start + 100]
            chunk_vecs: Optional[list[list[float]]] = None
            last_exc: Optional[Exception] = None
            for _attempt in range(len(keys)):
                g_idx, _ = self._pick_google_key(wire)
                if g_idx < 0:
                    break
                key_val = keys[g_idx]
                try:
                    if len(chunk) == 1:
                        url = f"https://generativelanguage.googleapis.com/v1beta/models/{wire}:embedContent"
                        payload = {
                            "content": {"parts": [{"text": chunk[0]}]},
                            "outputDimensionality": int(dimensions),
                        }
                    else:
                        url = f"https://generativelanguage.googleapis.com/v1beta/models/{wire}:batchEmbedContents"
                        payload = {
                            "requests": [
                                {
                                    "model": f"models/{wire}",
                                    "content": {"parts": [{"text": txt}]},
                                    "outputDimensionality": int(dimensions),
                                }
                                for txt in chunk
                            ]
                        }
                    r = await self._http.post(
                        url,
                        headers={"Content-Type": "application/json", "x-goog-api-key": key_val},
                        json=payload,
                        timeout=timeout,
                    )
                    if r.status_code in (401, 402, 403, 404, 429, 503):
                        self._cool_google_key(g_idx, wire, r.status_code, body_text=r.text)
                        last_exc = RuntimeError(f"Google embed HTTP {r.status_code}: {r.text[:160]}")
                        continue
                    if r.status_code >= 500:
                        last_exc = RuntimeError(f"Google embed HTTP {r.status_code}: {r.text[:160]}")
                        continue
                    r.raise_for_status()
                    body = r.json()
                    if len(chunk) == 1:
                        vals = list((body.get("embedding") or {}).get("values") or [])
                        chunk_vecs = [vals] if vals else []
                    else:
                        embs = body.get("embeddings") or []
                        chunk_vecs = [list(e.get("values") or []) for e in embs]
                    if len(chunk_vecs) == len(chunk) and all(chunk_vecs):
                        break
                    chunk_vecs = None
                except Exception as e:
                    last_exc = e
                    continue
            if not chunk_vecs:
                if last_exc:
                    log.debug("Google gemini-embedding-2 failed: %s", str(last_exc)[:160])
                return []
            out_vecs.extend(chunk_vecs)
        self._note_helper("embeddings", True, "")
        est_tok = sum(max(1, len(t) // 4) for t in clean_in)
        self._dispatch_usage(
            subsystem="embeddings",
            model=f"google/{wire}",
            input_tokens=est_tok,
            latency_ms=int((time.monotonic() - t0_g) * 1000),
            ok=True,
        )
        return out_vecs

    async def embed_texts(
        self,
        texts: list[str],
        *,
        model: str = "gemini-embedding-2",
        dimensions: int = 768,
        timeout: float = 25.0,
    ) -> list[list[float]]:
        """Batch embed texts via direct official Google GenAI `gemini-embedding-2` key pool FIRST (free tier),
        falling back to OpenCode Go `gemini-embedding-2` if Google keys are unconfigured or exhausted."""
        from . import llm as _facade

        if not texts:
            return []
        clean_in = [str(t or "")[:3000] for t in texts]
        if self.has_google_embeddings():
            g_res = await self._embed_texts_google(clean_in, dimensions=dimensions, timeout=timeout)
            if g_res:
                return g_res
        oc_ready = bool(self.settings.opencode_go_api_key) and (time.monotonic() >= _facade._OPENCODE_429_UNTIL)
        if not oc_ready:
            self._note_helper("embeddings", False)
            return []
        base_model = (model or "gemini-embedding-2").split("/", 1)[-1].strip() or "gemini-embedding-2"
        payload: dict[str, Any] = {
            "model": base_model,
            "input": clean_in,
            "dimensions": int(dimensions),
        }
        t0_emb = time.monotonic()
        try:
            r = await self._http.post(
                f"{EMBEDDINGS_BASE_URL}/embeddings",
                headers=self._opencode_headers("embeddings"),
                json=payload,
                timeout=timeout,
            )
        except httpx.HTTPError as e:
            self._note_helper("embeddings", False, f"{type(e).__name__}: {e}")
            raise
        if r.status_code == 429:
            self.mark_opencode_go_429(r.text, default_sec=600.0)
        elif r.status_code == 200:
            self.clear_opencode_go_429()
        self._note_helper("embeddings", r.status_code == 200, "" if r.status_code == 200 else r.text[:400])
        r.raise_for_status()
        body = r.json()
        data = body.get("data") or []
        emb_usage = body.get("usage") or {}
        emb_tok = int(emb_usage.get("prompt_tokens") or emb_usage.get("total_tokens") or sum(max(1, len(t) // 4) for t in clean_in))
        self._dispatch_usage(
            subsystem="embeddings",
            model=f"opencode-go/{base_model}",
            input_tokens=emb_tok,
            latency_ms=int((time.monotonic() - t0_emb) * 1000),
            ok=True,
        )
        data.sort(key=lambda x: int(x.get("index", 0)))
        return [list(item.get("embedding") or []) for item in data]
