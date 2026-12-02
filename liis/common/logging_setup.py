"""Logging helpers (stdlib ``logging`` only)."""

from __future__ import annotations

import logging
import logging.handlers
from pathlib import Path

_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


def setup_logging(name: str, log_dir: Path, filename: str, level: int = logging.INFO) -> logging.Logger:
    """Configure a rotating-file + stderr logger and return it.

    Falls back to stderr only if the log directory is not writable.
    """
    logger = logging.getLogger(name)
    logger.setLevel(level)
    if logger.handlers:
        return logger
    formatter = logging.Formatter(_FORMAT)
    stream = logging.StreamHandler()
    stream.setFormatter(formatter)
    logger.addHandler(stream)
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        fh = logging.handlers.RotatingFileHandler(
            log_dir / filename, maxBytes=5_000_000, backupCount=5, encoding="utf-8"
        )
        fh.setFormatter(formatter)
        logger.addHandler(fh)
    except OSError as exc:  # pragma: no cover - environment dependent
        logger.warning("File logging disabled: %s", exc)
    logger.propagate = False
    return logger
