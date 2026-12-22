from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
import threading
from typing import Iterator

import uvicorn

from .config import settings
from .db import Database
from .llm import LLMClient
from .telemetry import emit_event, get_bot_version, init_telemetry
from .telemetry_analytics import take_benchmark_snapshot
from .shadow_bench.branch import gc_expired_shadow_branches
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


class _Server(uvicorn.Server):
    """uvicorn re-raises the SIGTERM it caught once serve() returns (0.29+), and the default handler killed the
    process before run()'s finally: bot.stop() never ran, so art jobs in flight were neither drained nor saved
    for resume, and the DB was never closed (08.12: a restart at 07:41 lost three manga pages; systemd «Stopping»
    to «Stopped» took 1 s). The signal is still handled — it ends serve() — just not re-raised."""

    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        if threading.current_thread() is not threading.main_thread():
            yield
            return
        handled = (signal.SIGINT, signal.SIGTERM)
        original = {sig: signal.signal(sig, self.handle_exit) for sig in handled}
        try:
            yield
        finally:
            for sig, handler in original.items():
                signal.signal(sig, handler)


async def maintenance_loop(bot: SlavikUserbot) -> None:
    tick = 0
    # Startup snapshot if none recorded in last 30 min or version changed
    try:
        recent_snaps = await bot.db.list_benchmark_snapshots(chat_id=0, hours=2.0, limit=5)
        cur_ver = get_bot_version()
        last_snap = recent_snaps[-1] if recent_snaps else None
        if last_snap is None or (last_snap.get("bot_version") != cur_ver) or (
            __import__("time").time() - float(last_snap.get("ts") or 0) >= 1800.0
        ):
            await take_benchmark_snapshot(bot.db, chat_id=None, window_hours=24.0, note=f"boot:{cur_ver}")
    except Exception as e:
        log.debug("Initial benchmark snapshot skipped: %s", e)

    # Purge any shadow benchmark branches older than 24h on boot
    try:
        await asyncio.to_thread(gc_expired_shadow_branches, bot.settings.db_path.parent)
    except Exception as e:
        log.debug("Initial shadow branch GC skipped: %s", e)

    while True:
        await asyncio.sleep(900)  # every 15 min
        tick += 1
        try:
            chats = await bot.db.list_chats()
            for c in chats:
                if c.get("enabled"):
                    await bot.memory.maybe_compress_history(c["chat_id"])
            # Hourly Slavik Index + Usage snapshot for historical trend chart + 24h shadow branch GC
            if tick % 4 == 0:
                await take_benchmark_snapshot(bot.db, chat_id=None, window_hours=24.0, note="hourly")
                await bot.db.prune_old_records()
                await asyncio.to_thread(gc_expired_shadow_branches, bot.settings.db_path.parent)
        except asyncio.CancelledError:
            break
        except Exception as e:
            log.warning("Maintenance error: %s", e)


async def run() -> None:
    init_telemetry(settings.db_path.parent, enabled=True)
    emit_event("lifecycle", data={"phase": "starting", "web_port": settings.web_port})
    db = Database(settings.db_path)
    await db.connect()
    llm: LLMClient | None = None
    bot: SlavikUserbot | None = None
    maint: asyncio.Task | None = None
    try:
        llm = LLMClient(settings)
        await llm.restore_decisions_cooldown(db)
        llm.configure_custom_provider(
            await db.get_setting("custom_llm_base_url", ""),
            await db.get_setting("custom_llm_api_key", ""),
            await db.get_setting("custom_llm_models", ""),
        )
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
        server = _Server(uv_cfg)

        maint = asyncio.create_task(maintenance_loop(bot))
        log.info("Slavik Control Panel starting on http://%s:%s", settings.web_host, settings.web_port)
        emit_event("lifecycle", data={"phase": "ready", "authorized": bool(bot.authorized)})
        await server.serve()
    finally:
        emit_event("lifecycle", data={"phase": "stopping"})
        if maint is not None:
            maint.cancel()
            await asyncio.gather(maint, return_exceptions=True)
        closers = []
        if bot is not None:
            closers.append(("bot.stop", bot.stop))
        if llm is not None:
            closers.append(("llm.close", llm.close))
        closers.append(("db.close", db.close))
        for closer_name, closer in closers:
            try:
                await closer()
            except Exception as e:
                log.warning("Shutdown %s error: %s", closer_name, e)


def main() -> None:
    asyncio.run(run())


if __name__ == "__main__":
    main()
