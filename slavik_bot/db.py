"""Compatibility facade for Database and its public and private helpers."""
from __future__ import annotations

from . import db_base as _base
from .db_agenda import DbAgenda
from .db_base import asyncio
from .db_chats import DbChats
from .db_games import DbGames
from .db_personas import DbPersonas
from .db_quotas import DbQuotas
from .db_social import DbSocial
from .db_solutions import DbSolutions
from .db_stickers import DbStickers
from .db_traces import DbTraces
from .db_usage import DbUsage
from .db_vectors import DbVectors

# Preserve the original module bindings, including private helpers.
MIGRATIONS: list[tuple[str, str, str]]
globals().update({name: getattr(_base, name) for name in _base.__all__})


class Database(
    DbQuotas,
    DbStickers,
    DbSolutions,
    DbSocial,
    DbAgenda,
    DbPersonas,
    DbVectors,
    DbGames,
    DbTraces,
    DbUsage,
    DbChats,
):
    async def warm_read_caches(self) -> None:
        """Background startup warmup of heavy read-mostly RAM caches so the first live turn hits RAM in <1ms."""
        try:
            await asyncio.gather(
                self.list_stickers(approved_only=True),
                self.list_saved_gifs(approved_only=True),
                self.list_lore(),
                return_exceptions=True,
            )
        except Exception:
            pass
