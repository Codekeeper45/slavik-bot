from __future__ import annotations

import asyncio
import logging
import signal
import uvicorn

from .config import settings
from .db import Database
from .llm import LLMClient
from .telemetry import emit_event, init_telemetry
from .tg_client import SlavikUserbot
from .web_panel import create_app

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
# Silence noisy httpx/httpcore INFO logs so full request URLs never pollute journald
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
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
    init_telemetry(settings.db_path.parent, enabled=True)
    emit_event("lifecycle", data={"phase": "starting", "web_port": settings.web_port})
    db = Database(settings.db_path)
    await db.connect()
    llm = LLMClient(settings)
    bot = SlavikUserbot(settings, db, llm)
    maint: asyncio.Task | None = None
    try:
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
        emit_event("lifecycle", data={"phase": "ready", "authorized": bool(bot.authorized)})
        await server.serve()
    finally:
        emit_event("lifecycle", data={"phase": "stopping"})
        if maint is not None:
            maint.cancel()
            await asyncio.gather(maint, return_exceptions=True)
        for closer_name, closer in (("bot.stop", bot.stop), ("llm.close", llm.close), ("db.close", db.close)):
            try:
                await closer()
            except Exception as e:
                log.warning("Shutdown %s error: %s", closer_name, e)


def main() -> None:
    asyncio.run(run())


if __name__ == "__main__":
    main()
