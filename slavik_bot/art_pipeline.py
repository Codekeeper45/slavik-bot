"""Compatibility facade for the public and private art helpers and pipeline layers."""
from __future__ import annotations

from . import art_base as _base
from .art_submit import ArtSubmit
from .art_sync import ArtSync

# Preserve the original module bindings, including private helpers patched by callers.
globals().update({name: getattr(_base, name) for name in _base.__all__})


class ArtPipeline(ArtSubmit, ArtSync):
    pass
