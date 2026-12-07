"""Logging: console + rotating file, both passed through the redaction filter."""

from __future__ import annotations

import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

from etimad_monitor.redact import RedactingFilter

LOGGER_NAME = "etimad"
_FORMAT = "%(asctime)s %(levelname)-7s [%(stage)s] %(message)s"


class _StageDefault(logging.Filter):
    """Guarantee the custom ``stage``/``tender_id``/``tender_name`` attributes exist."""

    def filter(self, record: logging.LogRecord) -> bool:
        for attr, default in (("stage", "-"), ("tender_id", None), ("tender_name", None)):
            if not hasattr(record, attr):
                setattr(record, attr, default)
        return True


def get_logger() -> logging.Logger:
    return logging.getLogger(LOGGER_NAME)


def setup_logging(logs_dir: Path | None, level: str = "INFO") -> logging.Logger:
    logger = get_logger()
    logger.setLevel(level.upper())
    logger.propagate = False
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()

    formatter = logging.Formatter(_FORMAT)
    console = logging.StreamHandler(sys.stderr)
    handlers: list[logging.Handler] = [console]
    if logs_dir is not None:
        logs_dir.mkdir(parents=True, exist_ok=True)
        handlers.append(
            RotatingFileHandler(logs_dir / "etimad.log", maxBytes=5_000_000, backupCount=5, encoding="utf-8")
        )
    for handler in handlers:
        handler.setFormatter(formatter)
        handler.addFilter(_StageDefault())
        handler.addFilter(RedactingFilter())
        logger.addHandler(handler)
    return logger


class DatabaseLogHandler(logging.Handler):
    """Mirror log records into the ``monitoring_logs`` table for the current run."""

    def __init__(self, db, run_id: str, level: int = logging.INFO):
        super().__init__(level)
        self.db = db
        self.run_id = run_id
        self.addFilter(_StageDefault())
        self.addFilter(RedactingFilter())

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.db.log(
                run_id=self.run_id,
                level=record.levelname,
                stage=getattr(record, "stage", "-"),
                message=record.getMessage(),
                tender_id=getattr(record, "tender_id", None),
                tender_name=getattr(record, "tender_name", None),
            )
        except Exception:  # never let logging break the run
            self.handleError(record)
