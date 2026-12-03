"""Structured JSON logging utility with automatic PII redaction and Cloud Logging compatibility."""

from __future__ import annotations

import json
import logging
import sys
from datetime import UTC, datetime
from typing import Any

from app.security import redact_pii, redact_pii_dict

_STRUCTURED_ATTR = "_structured_fields"


class StructuredJsonFormatter(logging.Formatter):
    """Formats log records as single-line JSON compatible with Google Cloud Logging."""

    def format(self, record: logging.LogRecord) -> str:
        base: dict[str, Any] = {
            "timestamp": datetime.now(UTC).isoformat(),
            "severity": record.levelname,
            "logger": record.name,
            "message": redact_pii(record.getMessage()),
        }
        extra_fields = getattr(record, _STRUCTURED_ATTR, None)
        if isinstance(extra_fields, dict):
            base.update(redact_pii_dict(extra_fields))
        if record.exc_info:
            base["exception"] = redact_pii(self.formatException(record.exc_info))
        return json.dumps(base, default=str)


def get_structured_logger(name: str = "meal_planner") -> logging.Logger:
    """Return a logger configured with StructuredJsonFormatter (idempotent)."""
    logger = logging.getLogger(name)
    if not any(isinstance(h.formatter, StructuredJsonFormatter) for h in logger.handlers):
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(StructuredJsonFormatter())
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False
    return logger


def log_structured(
    logger: logging.Logger,
    level: int,
    event_name: str,
    message: str,
    **fields: Any,
) -> dict[str, Any]:
    """Emit a PII-scrubbed structured JSON log record and return the sanitized payload."""
    sanitized_fields = redact_pii_dict({"event": event_name, **fields})
    sanitized_message = redact_pii(message)
    logger.log(level, sanitized_message, extra={_STRUCTURED_ATTR: sanitized_fields})
    return {"message": sanitized_message, **sanitized_fields}
