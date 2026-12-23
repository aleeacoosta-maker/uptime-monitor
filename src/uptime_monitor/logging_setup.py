"""Structured logging: human readable text for development, JSON lines for production.

Context is attached with ``extra={...}``; both formatters render those fields.
"""

import json
import logging
import sys
from datetime import UTC, datetime
from typing import Literal

# Attributes that are not user context: LogRecord internals, plus uvicorn's ANSI-colored
# duplicate of the message.
_STANDARD_ATTRS = frozenset(
    vars(logging.LogRecord("", logging.INFO, "", 0, "", None, None)).keys()
) | {"message", "asctime", "color_message"}

# Loggers that would otherwise log full request URLs at INFO level. Notification URLs
# embed secrets (Discord webhook token, Telegram bot token), so they are kept quiet.
_NOISY_LOGGERS = ("httpx", "httpcore")


def _extra_fields(record: logging.LogRecord) -> dict[str, object]:
    return {
        key: value
        for key, value in vars(record).items()
        if key not in _STANDARD_ATTRS and not key.startswith("_")
    }


class JsonFormatter(logging.Formatter):
    """One JSON object per line, ready for Loki, ELK, CloudWatch..."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, object] = {
            "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(
                timespec="milliseconds"
            ),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        payload.update(_extra_fields(record))
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str, ensure_ascii=False)


class TextFormatter(logging.Formatter):
    """``2026-01-01 12:00:00 INFO     logger: message key=value``."""

    def __init__(self) -> None:
        super().__init__("%(asctime)s %(levelname)-8s %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S")

    def formatMessage(self, record: logging.LogRecord) -> str:  # noqa: N802 (stdlib API)
        message = super().formatMessage(record)
        extras = _extra_fields(record)
        if not extras:
            return message
        rendered = " ".join(f"{key}={value}" for key, value in extras.items())
        return f"{message} {rendered}"


def configure_logging(level: str = "INFO", fmt: Literal["text", "json"] = "text") -> None:
    """Configure the root logger once for the whole process (uvicorn included)."""
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(JsonFormatter() if fmt == "json" else TextFormatter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
    for name in _NOISY_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)
