"""Publish a compact status summary to PhoneBox (https://github.com/ersinkoc/phonebox).

PhoneBox turns an old phone into a desk panel driven by a desktop agent. The agent stores
values sent to ``POST /api/push/<key>`` and forwards them to the phone, where the plugin in
``integrations/phonebox/uptime-monitor`` renders them. ``value`` and ``sub`` follow the format of
the push example in PhoneBox's guide, which its built-in widget for pushed values can show
without the plugin.

Each payload carries a ``ttl``: if the monitor stops, PhoneBox drops the value instead of showing
a stale "all good" forever.

``schema`` numbers the payload format. Version 2 adds ``issues`` to each host: its active limit
alerts as data (kind, value, limit, since), so the plugin can word them in the panel's language;
``alerts`` keeps the same alerts as ready-made text for older plugins. ``cause`` does the same for
``reason``: why something is down, as data, or null when the plugin should show the text as is.
"""

import asyncio
import logging
import re
from collections.abc import Sequence
from datetime import datetime
from typing import Any

import httpx

from uptime_monitor.core.reporting import overall_status
from uptime_monitor.domain.hosts import (
    CPU,
    DISK_PREFIX,
    MEMORY,
    TEMPERATURE,
    UNREACHABLE,
    HostAlertRecord,
    HostSample,
    HostSummary,
)
from uptime_monitor.domain.models import ServiceStatus, ServiceSummary

logger = logging.getLogger(__name__)

PAYLOAD_SCHEMA = 2
MAX_SERVICES = 50  # keeps the payload far below PhoneBox's 64 KB limit
MAX_HOSTS = 10
MAX_ISSUES = 5
MAX_TEXT_LENGTH = 120
PUSH_TIMEOUT_SECONDS = 5.0
# Incidents are stored with the text of the error, written by core/checker.py and core/glances.py.
# The first pattern that matches gives the kind; its groups are the values the plugin words.
_CAUSES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("http", re.compile(r"HTTP (?P<status>\d{3}) inesperado \(esperado: (?P<expected>[\d, ]+)\)")),
    ("status", re.compile(r"HTTP (?P<status>\d{3}) al leer ")),
    ("timeout", re.compile(r"(?:Timeout tras|Sin respuesta en) (?P<seconds>[\d.]+) ?s")),
    ("keyword", re.compile(r"Palabra clave .+ no encontrada", re.S)),
    ("redirects", re.compile(r"Demasiadas redirecciones")),
    ("offline", re.compile(r"No responde: ")),
    ("auth", re.compile(r"Glances (?:pide|rechaza la) contraseña|Falta la contraseña")),
    ("certificate", re.compile(r"Error de conexión.*CERTIFICATE_VERIFY_FAILED", re.S)),
    (
        "dns",
        re.compile(
            r"Error de conexión.*(?:getaddrinfo|Name or service not known|nodename nor servname"
            r"|name resolution|No address associated)",
            re.S,
        ),
    ),
    ("connection", re.compile(r"Error de conexión")),
)
_STATUS_ORDER = {ServiceStatus.DOWN: 0, ServiceStatus.UNKNOWN: 1, ServiceStatus.UP: 2}


def _truncate(text: str) -> str:
    return text if len(text) <= MAX_TEXT_LENGTH else f"{text[: MAX_TEXT_LENGTH - 1]}…"


def _round(value: float | None, digits: int) -> float | None:
    return None if value is None else round(value, digits)


def describe_cause(reason: str | None) -> dict[str, Any] | None:
    """``reason`` as data (``kind`` and its values), or ``None`` when it is not a known error."""
    if not reason:
        return None
    for kind, pattern in _CAUSES:
        match = pattern.match(reason)
        if match is not None:
            return {"kind": kind, **match.groupdict()}
    return None


def ttl_seconds(interval_seconds: float) -> int:
    """How long PhoneBox keeps a value: four missed pushes, and never less than a minute."""
    return max(60, round(interval_seconds * 4))


def _service_entry(summary: ServiceSummary) -> dict[str, Any]:
    incident = summary.open_incident
    check = summary.last_check
    reason = incident.reason if incident is not None else None
    if reason is None and check is not None and not check.success:
        reason = check.error
    return {
        "name": summary.name,
        "status": summary.status.value,
        "uptime_24h": _round(summary.uptime_24h, 2),
        "latency_ms": _round(check.latency_ms if check is not None else None, 1),
        "down_since": incident.started_at.isoformat() if incident is not None else None,
        "reason": _truncate(reason) if reason else None,
        "cause": describe_cause(reason),
    }


def _issue(record: HostAlertRecord, summary: HostSummary) -> dict[str, Any]:
    """An active limit alert of a host as data: what is over which limit, and since when."""
    reading, limits = summary.last_reading, summary.limits
    kind, mount, value, limit = "other", None, None, None
    if record.key == CPU:
        kind, limit = "cpu", limits.cpu_percent
        value = reading.cpu_percent if reading is not None else None
    elif record.key == MEMORY:
        kind, limit = "memory", limits.memory_percent
        value = reading.memory_percent if reading is not None else None
    elif record.key == TEMPERATURE:
        kind, limit = "temperature", limits.temperature_c
        value = reading.temperature_c if reading is not None else None
    elif record.key.startswith(DISK_PREFIX):
        kind, mount, limit = "disk", record.key.removeprefix(DISK_PREFIX), limits.disk_percent
        value = _disk_percent(reading, mount)
    return {
        "kind": kind,
        "mount": mount,
        "value": _round(value, 1),
        "limit": limit,
        "since": record.started_at.isoformat(),
        "reason": _truncate(record.reason) if record.reason else None,
    }


def _disk_percent(reading: HostSample | None, mount: str) -> float | None:
    disks = reading.disks if reading is not None else ()
    return next((disk.percent for disk in disks if disk.mount == mount), None)


def _host_entry(summary: HostSummary) -> dict[str, Any]:
    reading = summary.last_reading if summary.status is not ServiceStatus.DOWN else None
    disks = reading.disks if reading is not None else ()
    fullest = max(disks, key=lambda disk: disk.percent, default=None)
    limit_alerts = [record for record in summary.alerts if record.key != UNREACHABLE]
    alerts = [record.reason for record in limit_alerts if record.reason]
    down = next((r for r in summary.alerts if r.key == UNREACHABLE), None)
    return {
        "name": summary.name,
        "status": summary.status.value,
        "down_since": down.started_at.isoformat() if down is not None else None,
        "reason": _truncate(down.reason) if down is not None and down.reason else None,
        "cause": describe_cause(down.reason) if down is not None else None,
        "cpu": _round(reading.cpu_percent, 1) if reading is not None else None,
        "memory": _round(reading.memory_percent, 1) if reading is not None else None,
        "disk": _round(fullest.percent, 1) if fullest is not None else None,
        "disk_mount": fullest.mount if fullest is not None else None,
        "temperature": _round(reading.temperature_c, 1) if reading is not None else None,
        "alerts": [_truncate(alert) for alert in alerts[:MAX_ISSUES]],
        "issues": [_issue(record, summary) for record in limit_alerts[:MAX_ISSUES]],
    }


def build_payload(
    summaries: Sequence[ServiceSummary],
    now: datetime,
    *,
    interval_seconds: float,
    hosts: Sequence[HostSummary] = (),
) -> dict[str, Any]:
    """JSON document pushed to PhoneBox. Failing services come first.

    A host that does not respond counts as down, like a service; its resources travel apart,
    in ``hosts``.
    """
    ordered = sorted(summaries, key=lambda summary: _STATUS_ORDER[summary.status])
    statuses = [summary.status for summary in summaries] + [host.status for host in hosts]
    down = [summary.name for summary in ordered if summary.status is ServiceStatus.DOWN]
    down += [host.name for host in hosts if host.status is ServiceStatus.DOWN]
    up = statuses.count(ServiceStatus.UP)
    total = len(statuses)

    if not total:
        value, sub = "Sin enlaces", "Añádelos con el botón + del dashboard"
    elif down:
        value = "1 caído" if len(down) == 1 else f"{len(down)} caídos"
        sub = ", ".join(down)
    elif up == total:
        value, sub = "Todo operativo", f"{up}/{total} {'OK' if hosts else 'servicios OK'}"
    else:
        value, sub = "Sin datos", "Esperando los primeros checks"

    return {
        "schema": PAYLOAD_SCHEMA,
        "value": value,
        "sub": _truncate(sub),
        "status": overall_status(statuses).value,
        "total": total,
        "up": up,
        "down": len(down),
        "services": [_service_entry(summary) for summary in ordered[:MAX_SERVICES]],
        "hosts": [_host_entry(host) for host in hosts[:MAX_HOSTS]],
        "generated_at": now.isoformat(),
        "interval_seconds": interval_seconds,
        "ttl": ttl_seconds(interval_seconds),
    }


def _describe_error(exc: Exception) -> str:
    """Short, URL-free description of a failed push."""
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    if isinstance(exc, TimeoutError | httpx.TimeoutException):
        return f"timeout after {PUSH_TIMEOUT_SECONDS:g}s"
    return type(exc).__name__


class PhoneboxPublisher:
    """Posts status summaries to the PhoneBox agent; failures are logged, never raised.

    Only the first failure of a streak is logged as a warning (PhoneBox may simply be closed),
    and the recovery once, so an absent PhoneBox does not flood the logs.
    """

    def __init__(
        self, client: httpx.AsyncClient, push_url: str, *, interval_seconds: float
    ) -> None:
        self._client = client
        self._push_url = push_url
        self.interval_seconds = interval_seconds
        self._healthy = True

    async def publish(
        self,
        summaries: Sequence[ServiceSummary],
        now: datetime,
        *,
        hosts: Sequence[HostSummary] = (),
    ) -> bool:
        payload = build_payload(summaries, now, interval_seconds=self.interval_seconds, hosts=hosts)
        try:
            async with asyncio.timeout(PUSH_TIMEOUT_SECONDS):
                response = await self._client.post(self._push_url, json=payload)
            response.raise_for_status()
        except (httpx.HTTPError, TimeoutError) as exc:
            if self._healthy:
                logger.warning("PhoneBox push failed", extra={"error": _describe_error(exc)})
            self._healthy = False
            return False
        if not self._healthy:
            logger.info("PhoneBox push restored")
        self._healthy = True
        return True
