from __future__ import annotations

import asyncio
import logging
import signal
import uvicorn

from .config import settings
from .db import Database
from .llm import LLMClient
from .tg_client import SlavikUserbot
from .web_panel import create_app

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
log = logging.getLogger("slavik.main")


async def maintenance_loop(bot: SlavikUserbot) -> None:
    while True:
        await asyncio.sleep(900)  # every 15 min
        try:
            chats = await bot.db.list_chats()
            for c in chats:
                if c.get("enabled"):
                    await bot.memory.maybe_compress_history(c["chat_id"])
        except asyncio.CancelledError:
            break
        except Exception as e:
            log.warning("Maintenance error: %s", e)


async def run() -> None:
    db = Database(settings.db_path)
    await db.connect()
    llm = LLMClient(settings)
    bot = SlavikUserbot(settings, db, llm)
    await bot.start()

    app = create_app(settings, db, llm, bot)
    uv_cfg = uvicorn.Config(
        app,
        host=settings.web_host,
        port=settings.web_port,
        log_level="info",
        access_log=False,
    )
    server = uvicorn.Server(uv_cfg)

    maint = asyncio.create_task(maintenance_loop(bot))
    log.info("Slavik Control Panel starting on http://%s:%s", settings.web_host, settings.web_port)
    try:
        await server.serve()
    finally:
        maint.cancel()
        await bot.stop()
        await llm.close()
        await db.close()


def main() -> None:
    asyncio.run(run())


if __name__ == "__main__":
    main()
