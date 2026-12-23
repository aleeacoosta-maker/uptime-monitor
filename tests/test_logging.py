"""Structured logging formatters."""

import json
import logging

import pytest

from uptime_monitor.logging_setup import JsonFormatter, TextFormatter, configure_logging


def make_record(**extra: object) -> logging.LogRecord:
    record = logging.LogRecord(
        "uptime_monitor.test", logging.WARNING, __file__, 1, "Service is DOWN", None, None
    )
    record.__dict__.update(extra)
    return record


def test_json_formatter_includes_extra_fields() -> None:
    line = JsonFormatter().format(make_record(service="api", status_code=503))

    payload = json.loads(line)
    assert payload["level"] == "WARNING"
    assert payload["logger"] == "uptime_monitor.test"
    assert payload["message"] == "Service is DOWN"
    assert payload["service"] == "api"
    assert payload["status_code"] == 503
    assert payload["timestamp"].endswith("+00:00")


def test_text_formatter_appends_extra_fields() -> None:
    line = TextFormatter().format(make_record(service="api", color_message="\x1b[36mignored"))

    assert line.endswith("WARNING  uptime_monitor.test: Service is DOWN service=api")


def test_configure_logging_silences_url_logging_libraries() -> None:
    configure_logging("DEBUG", "json")

    root = logging.getLogger()
    assert isinstance(root.handlers[0].formatter, JsonFormatter)
    assert logging.getLogger("httpx").getEffectiveLevel() == logging.WARNING


@pytest.mark.parametrize("fmt", ["text", "json"])
def test_configure_logging_replaces_handlers(fmt: str) -> None:
    configure_logging("INFO", "json" if fmt == "json" else "text")

    assert len(logging.getLogger().handlers) == 1
