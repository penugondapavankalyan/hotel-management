"""Logging setup: one structured, one-line-per-record format, to the console and a per-run file."""

from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path

LOG_FORMAT = "ts=%(asctime)s level=%(levelname)s logger=%(name)s msg=%(message)s"

# Libraries that log every request at INFO; with 1 s polling that drowns real events.
_NOISY_LOGGERS = ("httpx", "httpcore")

_HANDLER_MARK = "_hotel_agent_handler"


def configure_logging(level: str | int, log_dir: Path | None = None) -> Path | None:
    """Configure the root logger once (idempotent: calling again replaces our handlers).

    With ``log_dir`` every record is also written to ``<log_dir>/run-YYYYMMDD-HHMMSS.log`` (a new
    file per process start, full tracebacks included). Returns that file's path, or None.
    Tracebacks logged with ``logger.exception`` follow the record line, as usual.
    """
    root = logging.getLogger()
    for existing in list(root.handlers):
        if getattr(existing, _HANDLER_MARK, False):
            existing.close()
            root.removeHandler(existing)

    formatter = logging.Formatter(LOG_FORMAT)
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    log_file: Path | None = None
    if log_dir is not None:
        log_dir.mkdir(parents=True, exist_ok=True)
        log_file = log_dir / f"run-{datetime.now():%Y%m%d-%H%M%S}.log"
        handlers.append(logging.FileHandler(log_file, encoding="utf-8"))

    for handler in handlers:
        handler.setFormatter(formatter)
        setattr(handler, _HANDLER_MARK, True)
        root.addHandler(handler)
    root.setLevel(level)

    for name in _NOISY_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)
    return log_file
