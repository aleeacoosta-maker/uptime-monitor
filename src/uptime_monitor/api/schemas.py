"""Response models of the public API (decoupled from the domain dataclasses)."""

from collections.abc import Sequence
from dataclasses import asdict
from datetime import datetime, timedelta
from typing import Literal, Self

from pydantic import BaseModel, Field

from uptime_monitor.core.reporting import overall_status
from uptime_monitor.domain.hosts import HostSummary
from uptime_monitor.domain.models import (
    CheckResult,
    Incident,
    ServiceStatus,
    ServiceSummary,
)


class CheckOut(BaseModel):
    checked_at: datetime
    success: bool
    status_code: int | None
    latency_ms: float | None
    error: str | None
    attempts: int

    @classmethod
    def from_domain(cls, check: CheckResult) -> Self:
        return cls(
            checked_at=check.checked_at,
            success=check.success,
            status_code=check.status_code,
            latency_ms=check.latency_ms,
            error=check.error,
            attempts=check.attempts,
        )


class IncidentOut(BaseModel):
    id: int
    service_name: str
    started_at: datetime
    ended_at: datetime | None
    ongoing: bool
    duration_seconds: float
    reason: str | None

    @classmethod
    def from_domain(cls, incident: Incident, now: datetime) -> Self:
        return cls(
            id=incident.id,
            service_name=incident.service_name,
            started_at=incident.started_at,
            ended_at=incident.ended_at,
            ongoing=incident.is_open,
            duration_seconds=round(incident.duration(now).total_seconds(), 3),
            reason=incident.reason,
        )


class UptimeOut(BaseModel):
    last_24h: float | None = Field(description="Uptime % over the last 24 hours")
    last_7d: float | None = Field(description="Uptime % over the last 7 days")
    last_30d: float | None = Field(description="Uptime % over the last 30 days")


class LatencyOut(BaseModel):
    last_ms: float | None
    avg_24h_ms: float | None
    p95_24h_ms: float | None


class SslOut(BaseModel):
    expires_at: datetime | None
    days_left: int | None


class ServiceOut(BaseModel):
    name: str
    url: str
    status: ServiceStatus
    last_check: CheckOut | None
    uptime: UptimeOut
    latency: LatencyOut
    ssl: SslOut
    open_incident: IncidentOut | None
    hourly_uptime: list[float | None] = Field(
        description="Uptime % per hour for the last 24 hours, oldest first (null = no data)"
    )
    latency_history: list[float | None] = Field(
        description="Latency (ms) of the most recent checks, oldest first (null = failed check)"
    )

    @classmethod
    def from_summary(cls, summary: ServiceSummary, now: datetime) -> Self:
        last = summary.last_check
        expires = summary.ssl_expires_at
        return cls(
            name=summary.name,
            url=summary.url,
            status=summary.status,
            last_check=None if last is None else CheckOut.from_domain(last),
            uptime=UptimeOut(
                last_24h=summary.uptime_24h,
                last_7d=summary.uptime_7d,
                last_30d=summary.uptime_30d,
            ),
            latency=LatencyOut(
                last_ms=None if last is None else last.latency_ms,
                avg_24h_ms=summary.latency_24h.avg_ms,
                p95_24h_ms=summary.latency_24h.p95_ms,
            ),
            ssl=SslOut(
                expires_at=expires,
                days_left=None if expires is None else (expires - now) // timedelta(days=1),
            ),
            open_incident=(
                None
                if summary.open_incident is None
                else IncidentOut.from_domain(summary.open_incident, now)
            ),
            hourly_uptime=list(summary.hourly_uptime),
            latency_history=list(summary.recent_latencies),
        )


class DiskOut(BaseModel):
    mount: str
    device: str
    fs_type: str
    total_bytes: int
    used_bytes: int
    percent: float


class HostAlertOut(BaseModel):
    key: str = Field(description="cpu, memory, temperature, disk:<mount> or unreachable")
    reason: str | None
    since: datetime


class HostLimitsOut(BaseModel):
    cpu_percent: float | None
    memory_percent: float | None
    disk_percent: float | None
    temperature_c: float | None


class HostOut(BaseModel):
    """A machine read through Glances. Values come from the latest sample with data."""

    name: str
    url: str
    status: ServiceStatus
    sampled_at: datetime | None = Field(description="Time of the latest sample with data")
    last_attempt_at: datetime | None = Field(description="Time of the latest sample attempt")
    error: str | None = Field(description="Why the latest attempt failed (null if it worked)")
    hostname: str | None
    os_name: str | None
    uptime_seconds: float | None
    cpu_percent: float | None
    cpu_cores: int | None
    load_1m: float | None
    memory_percent: float | None
    memory_used_bytes: int | None
    memory_total_bytes: int | None
    temperature_c: float | None
    temperature_label: str | None
    disks: list[DiskOut]
    availability_24h: float | None = Field(description="% of samples with data in 24 hours")
    limits: HostLimitsOut
    alerts: list[HostAlertOut]
    cpu_history: list[float | None] = Field(
        description="Mean CPU % per 30 minutes over the last 24 hours, oldest first"
    )
    memory_history: list[float | None] = Field(
        description="Mean RAM % per 30 minutes over the last 24 hours, oldest first"
    )

    @classmethod
    def from_summary(cls, summary: HostSummary) -> Self:
        reading = summary.last_reading
        last = summary.last_sample
        limits = summary.limits
        return cls(
            name=summary.name,
            url=summary.url,
            status=summary.status,
            sampled_at=None if reading is None else reading.sampled_at,
            last_attempt_at=None if last is None else last.sampled_at,
            error=None if last is None or last.reachable else last.error,
            hostname=None if reading is None else reading.hostname,
            os_name=None if reading is None else reading.os_name,
            uptime_seconds=None if reading is None else reading.uptime_seconds,
            cpu_percent=None if reading is None else reading.cpu_percent,
            cpu_cores=None if reading is None else reading.cpu_cores,
            load_1m=None if reading is None else reading.load_1m,
            memory_percent=None if reading is None else reading.memory_percent,
            memory_used_bytes=None if reading is None else reading.memory_used_bytes,
            memory_total_bytes=None if reading is None else reading.memory_total_bytes,
            temperature_c=None if reading is None else reading.temperature_c,
            temperature_label=None if reading is None else reading.temperature_label,
            disks=[] if reading is None else [DiskOut(**asdict(disk)) for disk in reading.disks],
            availability_24h=summary.availability_24h,
            limits=HostLimitsOut(
                cpu_percent=limits.cpu_percent,
                memory_percent=limits.memory_percent,
                disk_percent=limits.disk_percent,
                temperature_c=limits.temperature_c,
            ),
            alerts=[
                HostAlertOut(key=record.key, reason=record.reason, since=record.started_at)
                for record in summary.alerts
            ],
            cpu_history=list(summary.cpu_history),
            memory_history=list(summary.memory_history),
        )


class StatusResponse(BaseModel):
    generated_at: datetime
    overall: ServiceStatus
    services: list[ServiceOut]
    hosts: list[HostOut] = Field(default_factory=list)
    recent_incidents: list[IncidentOut]
    editable: bool = Field(
        default=False,
        description="Whether this client may add and remove services (dashboard on this machine)",
    )

    @classmethod
    def build(
        cls,
        summaries: Sequence[ServiceSummary],
        incidents: Sequence[Incident],
        now: datetime,
        *,
        hosts: Sequence[HostSummary] = (),
        editable: bool = False,
    ) -> Self:
        statuses = [summary.status for summary in summaries] + [host.status for host in hosts]
        return cls(
            generated_at=now,
            overall=overall_status(statuses),
            services=[ServiceOut.from_summary(summary, now) for summary in summaries],
            hosts=[HostOut.from_summary(host) for host in hosts],
            recent_incidents=[IncidentOut.from_domain(incident, now) for incident in incidents],
            editable=editable,
        )


class HealthResponse(BaseModel):
    status: Literal["ok", "error"]
    database: bool
    version: str
