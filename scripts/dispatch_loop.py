
import logging
import time

from app.core.config import get_settings
from app.core.logging import configure_logging
from app.db.session import SessionLocal
from app.services.matching_service import MatchingConfig, run_dispatch_tick

logger = logging.getLogger("dispatch_loop")


def main(interval_seconds: float = 2.0) -> None:
    settings = get_settings()
    configure_logging(settings.log_level)
    config = MatchingConfig.from_settings(settings)
    logger.info("dispatch loop started (every %.1fs); Ctrl+C to stop", interval_seconds)
    try:
        while True:
            try:
                with SessionLocal() as db:
                    result = run_dispatch_tick(db, config)
                if result.rides_processed:
                    logger.info("tick: %s", result)
            except Exception:
                logger.exception("tick failed")
            time.sleep(interval_seconds)
    except KeyboardInterrupt:
        logger.info("dispatch loop stopped")


if __name__ == "__main__":
    main()