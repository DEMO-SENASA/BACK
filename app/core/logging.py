import logging
import sys

from app.core.config import Settings

_HANDLER_NAME = "app-console"


def configure_logging(settings: Settings) -> None:
    """Configura el logger "app" (sin tocar el root) para que sus INFO salgan por consola."""
    logger = logging.getLogger("app")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    if any(h.get_name() == _HANDLER_NAME for h in logger.handlers):
        return
    handler = logging.StreamHandler(sys.stderr)
    handler.set_name(_HANDLER_NAME)
    handler.setFormatter(logging.Formatter("%(levelname)s:     %(name)s - %(message)s"))
    logger.addHandler(handler)
