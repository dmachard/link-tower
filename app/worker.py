"""Dedicated worker entrypoint (scheduler + scraping + enrichment + auto-export)."""
import asyncio
import os
import signal

from app.core.config import settings
from app.core.scheduler import scheduler_loop
from app.db.database import init_db
import logging

logger = logging.getLogger(__name__)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)


async def run_worker():
    os.makedirs(settings.POSTER_DIR, exist_ok=True)
    os.makedirs("data/error_dumps", exist_ok=True)
    logger.info(f"[WORKER] Starting DDL Tower worker (version={settings.APP_VERSION}, web_api={settings.WEB_API_URL or 'local'})")
    await init_db()
    await scheduler_loop()


def main():
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    task = loop.create_task(run_worker())

    def _stop(*_):
        logger.info("[WORKER] Shutdown signal received, stopping...")
        task.cancel()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _stop)
        except NotImplementedError:
            pass

    try:
        loop.run_until_complete(task)
    except asyncio.CancelledError:
        pass
    finally:
        loop.close()


if __name__ == "__main__":
    main()
