"""Builds per-service summaries from persisted data, shared by the API, the CLI and PhoneBox."""

from collections.abc import Iterable, Sequence
from datetime import datetime, timedelta

from uptime_monitor.core.evaluator import derive_status
from uptime_monitor.core.host_evaluator import derive_host_status
from uptime_monitor.domain.hosts import HostAlertRecord, HostConfig, HostSummary
from uptime_monitor.domain.models import (
    LatencyStats,
    ServiceConfig,
    ServiceStatus,
    ServiceSummary,
)
from uptime_monitor.storage.repository import SQLiteRepository

HISTORY_HOURS = 24
LATENCY_POINTS = 40
HOST_HISTORY_POINTS = 48  # one point every 30 minutes over 24 hours


def overall_status(statuses: Sequence[ServiceStatus]) -> ServiceStatus:
    """DOWN if any service is down, UP if at least one is up, UNKNOWN otherwise."""
    if ServiceStatus.DOWN in statuses:
        return ServiceStatus.DOWN
    if ServiceStatus.UP in statuses:
        return ServiceStatus.UP
    return ServiceStatus.UNKNOWN


NO_LATENCY = LatencyStats(avg_ms=None, p95_ms=None, samples=0)


def build_summaries(
    repository: SQLiteRepository,
    services: Iterable[ServiceConfig],
    now: datetime,
    *,
    detail: bool = True,
) -> list[ServiceSummary]:
    """Summaries of ``services``.

    ``detail=False`` skips what only the dashboard shows (7 and 30 day uptime, latency
    percentiles, SSL expiry, hourly and recent history) and leaves it empty: the PhoneBox push,
    built every few seconds, needs only the status, the last check and the 24 h uptime.
    """
    open_incidents = {incident.service_name: incident for incident in repository.open_incidents()}
    summaries: list[ServiceSummary] = []
    for service in services:
        name = service.name
        last_check = repository.last_check(name)
        open_incident = open_incidents.get(name)
        summaries.append(
            ServiceSummary(
                name=name,
                url=str(service.url),
                status=derive_status(open_incident, last_check),
                last_check=last_check,
                uptime_24h=repository.uptime_percent(name, now - timedelta(hours=24)),
                uptime_7d=repository.uptime_percent(name, now - timedelta(days=7))
                if detail
                else None,
                uptime_30d=repository.uptime_percent(name, now - timedelta(days=30))
                if detail
                else None,
                latency_24h=repository.latency_stats(name, now - timedelta(hours=24))
                if detail
                else NO_LATENCY,
                ssl_expires_at=repository.latest_ssl_expiry(name) if detail else None,
                open_incident=open_incident,
                hourly_uptime=repository.hourly_uptime(name, now, HISTORY_HOURS) if detail else (),
                recent_latencies=repository.recent_latencies(name, LATENCY_POINTS)
                if detail
                else (),
            )
        )
    return summaries


def build_host_summaries(
    repository: SQLiteRepository,
    hosts: Iterable[HostConfig],
    now: datetime,
    *,
    detail: bool = True,
) -> list[HostSummary]:
    """Summaries of ``hosts``; ``detail=False`` skips the 24 h history and availability."""
    alerts_by_host: dict[str, list[HostAlertRecord]] = {}
    for record in repository.host_alerts():
        alerts_by_host.setdefault(record.host_name, []).append(record)
    summaries: list[HostSummary] = []
    for host in hosts:
        alerts = tuple(alerts_by_host.get(host.name, ()))
        last_sample = repository.last_host_sample(host.name)
        last_reading = (
            last_sample
            if last_sample is not None and last_sample.reachable
            else repository.last_host_sample(host.name, reachable_only=True)
        )
        cpu_history, memory_history = (
            repository.host_history(host.name, now, hours=HISTORY_HOURS, points=HOST_HISTORY_POINTS)
            if detail
            else ((), ())
        )
        summaries.append(
            HostSummary(
                name=host.name,
                url=str(host.url),
                status=derive_host_status(last_reading, alerts),
                limits=host.limits,
                last_sample=last_sample,
                last_reading=last_reading,
                availability_24h=repository.host_availability(
                    host.name, now - timedelta(hours=HISTORY_HOURS)
                )
                if detail
                else None,
                cpu_history=cpu_history,
                memory_history=memory_history,
                alerts=alerts,
            )
        )
    return summaries
