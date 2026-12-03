"""CLI entrypoint for starting the Tally XML ingestion service."""

from __future__ import annotations

import logging
import signal
import sys
import threading

from tally_ingestor.config import Config
from tally_ingestor.server import create_server


def main() -> int:
    config = Config.from_env()
    logging.basicConfig(
        level=getattr(logging, config.log_level, logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    server = create_server(config)
    logger = logging.getLogger("tally_ingestor")
    logger.info("server_listening host=%s port=%d", config.host, config.port)

    def _shutdown(_signum: int, _frame: object) -> None:
        logger.info("server_shutting_down")
        # server.shutdown() blocks until serve_forever() exits, so invoke it off the signal thread.
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _shutdown)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
