"""Modular FastAPI /api/v2 control plane for Slavik Admin Panel 2.0 (v5.1–v6.0)."""
from __future__ import annotations

from typing import Callable

from fastapi import Depends, FastAPI

from .deps import PanelContext
from .routers import engine as engine_router
from .routers import games as games_router
from .routers import games_sim as games_sim_router
from .routers import graph as graph_router
from .routers import participants as participants_router
from .routers import recall as recall_router
from .routers import telemetry as telemetry_router
from .routers import world as world_router


def register_panel_v2(app: FastAPI, pctx: PanelContext, require_auth: Callable) -> None:
    """Attach all /api/v2 routers to the existing Slavik FastAPI app."""
    app.state.panel_ctx = pctx
    deps = [Depends(require_auth)]
    for mod in (recall_router, participants_router, world_router, graph_router, engine_router, telemetry_router, games_router, games_sim_router):
        app.include_router(mod.build_router(pctx), prefix="/api/v2", dependencies=deps)
