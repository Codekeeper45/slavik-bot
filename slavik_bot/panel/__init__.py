"""Modular FastAPI /api/v2 control plane for Slavik Admin Panel 2.0 (v5.1+)."""
from __future__ import annotations

from typing import Callable

from fastapi import Depends, FastAPI

from .deps import PanelContext
from .routers import recall as recall_router


def register_panel_v2(app: FastAPI, pctx: PanelContext, require_auth: Callable) -> None:
    """Attach all /api/v2 routers to the existing Slavik FastAPI app."""
    app.state.panel_ctx = pctx
    deps = [Depends(require_auth)]
    app.include_router(recall_router.build_router(pctx), prefix="/api/v2", dependencies=deps)
