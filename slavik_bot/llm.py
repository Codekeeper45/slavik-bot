"""LLMClient facade for the shared helpers and provider layers.

The OpenCode cooldown, image fallback lists and telemetry hook are resolved
through this module at call time so all layers see the same bindings.
"""
from __future__ import annotations

from .llm_base import *  # noqa: F401,F403 — preserve public and private imports
from .llm_embeddings import LLMEmbeddings
from .llm_images import LLMImages
from .llm_safety import LLMSafety
from .llm_speech import LLMSpeech


class LLMClient(LLMImages, LLMSafety, LLMSpeech, LLMEmbeddings):
    pass
