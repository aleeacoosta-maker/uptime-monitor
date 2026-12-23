"""Prometheus text exposition format (v0.0.4), rendered without extra dependencies."""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field

from uptime_monitor import __version__
from uptime_monitor.domain.hosts import HostSummary
from uptime_monitor.domain.models import ServiceStatus, ServiceSummary

CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"

_STATUS_VALUE = {ServiceStatus.UP: 1.0, ServiceStatus.DOWN: 0.0, ServiceStatus.UNKNOWN: -1.0}


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _number(value: float) -> str:
    return f"{value:.10g}"


@dataclass(slots=True)
class _Family:
    """A gauge metric family and its samples (samples with a ``None`` value are skipped)."""

    name: str
    description: str
    samples: list[tuple[dict[str, str], float]] = field(default_factory=list)

    def add(self, value: float | None, **labels: str) -> None:
        if value is not None:
            self.samples.append((labels, value))

    def render(self) -> Iterable[str]:
        yield f"# HELP {self.name} {self.description}"
        yield f"# TYPE {self.name} gauge"
        for labels, value in self.samples:
            rendered = ",".join(f'{key}="{_escape(val)}"' for key, val in labels.items())
            yield f"{self.name}{{{rendered}}} {_number(value)}"


def _ratio(percent: float | None) -> float | None:
    return None if percent is None else percent / 100


def _seconds(milliseconds: float | None) -> float | None:
    return None if milliseconds is None else milliseconds / 1000


def _host_families(hosts: Sequence[HostSummary]) -> tuple[_Family, ...]:
    up = _Family(
        "uptime_monitor_host_up", "Host status: 1 sending data, 0 not responding, -1 unknown."
    )
    sampled = _Family(
        "uptime_monitor_host_last_sample_timestamp_seconds", "UNIX time of the last host data."
    )
    cpu = _Family("uptime_monitor_host_cpu_ratio", "CPU usage (0-1).")
    load = _Family("uptime_monitor_host_load1", "Load average over 1 minute.")
    memory = _Family("uptime_monitor_host_memory_ratio", "RAM usage (0-1).")
    memory_used = _Family("uptime_monitor_host_memory_used_bytes", "RAM in use.")
    memory_total = _Family("uptime_monitor_host_memory_total_bytes", "Total RAM.")
    temperature = _Family("uptime_monitor_host_temperature_celsius", "Hottest temperature sensor.")
    uptime = _Family("uptime_monitor_host_uptime_seconds", "Time since the host booted.")
    disk = _Family("uptime_monitor_host_disk_used_ratio", "Disk usage (0-1).")
    disk_size = _Family("uptime_monitor_host_disk_size_bytes", "Disk size.")
    alerts = _Family("uptime_monitor_host_alerts_active", "Active alerts of the host.")

    for summary in hosts:
        host = summary.name
        up.add(_STATUS_VALUE[summary.status], host=host)
        alerts.add(len(summary.alerts), host=host)
        reading = summary.last_reading
        if reading is None:
            continue
        sampled.add(reading.sampled_at.timestamp(), host=host)
        cpu.add(_ratio(reading.cpu_percent), host=host)
        load.add(reading.load_1m, host=host)
        memory.add(_ratio(reading.memory_percent), host=host)
        memory_used.add(reading.memory_used_bytes, host=host)
        memory_total.add(reading.memory_total_bytes, host=host)
        temperature.add(reading.temperature_c, host=host)
        uptime.add(reading.uptime_seconds, host=host)
        for item in reading.disks:
            disk.add(_ratio(item.percent), host=host, mount=item.mount)
            disk_size.add(item.total_bytes, host=host, mount=item.mount)
    return (
        up,
        sampled,
        cpu,
        load,
        memory,
        memory_used,
        memory_total,
        temperature,
        uptime,
        disk,
        disk_size,
        alerts,
    )


def render_metrics(summaries: Sequence[ServiceSummary], hosts: Sequence[HostSummary] = ()) -> str:
    info = _Family("uptime_monitor_info", "Build information.")
    status = _Family(
        "uptime_monitor_service_up", "Service status: 1 up, 0 down, -1 unknown (no data yet)."
    )
    last_success = _Family(
        "uptime_monitor_last_check_success", "1 if the last check succeeded, 0 otherwise."
    )
    last_check = _Family(
        "uptime_monitor_last_check_timestamp_seconds", "UNIX time of the last check."
    )
    latency = _Family("uptime_monitor_response_time_seconds", "Response time of the last check.")
    latency_avg = _Family(
        "uptime_monitor_response_time_avg_seconds", "Mean response time of successful checks."
    )
    latency_p95 = _Family(
        "uptime_monitor_response_time_p95_seconds", "p95 response time of successful checks."
    )
    uptime = _Family("uptime_monitor_uptime_ratio", "Ratio of successful checks in the window.")
    incident = _Family("uptime_monitor_incident_open", "1 if the service has an open incident.")
    ssl_expiry = _Family(
        "uptime_monitor_ssl_expiry_timestamp_seconds", "UNIX time when the certificate expires."
    )

    info.add(1, version=__version__)
    for summary in summaries:
        service = summary.name
        status.add(_STATUS_VALUE[summary.status], service=service)
        incident.add(0 if summary.open_incident is None else 1, service=service)
        if summary.last_check is not None:
            last_success.add(float(summary.last_check.success), service=service)
            last_check.add(summary.last_check.checked_at.timestamp(), service=service)
            latency.add(_seconds(summary.last_check.latency_ms), service=service)
        latency_avg.add(_seconds(summary.latency_24h.avg_ms), service=service, window="24h")
        latency_p95.add(_seconds(summary.latency_24h.p95_ms), service=service, window="24h")
        uptime.add(_ratio(summary.uptime_24h), service=service, window="24h")
        uptime.add(_ratio(summary.uptime_7d), service=service, window="7d")
        uptime.add(_ratio(summary.uptime_30d), service=service, window="30d")
        if summary.ssl_expires_at is not None:
            ssl_expiry.add(summary.ssl_expires_at.timestamp(), service=service)

    families = (
        info,
        status,
        last_success,
        last_check,
        latency,
        latency_avg,
        latency_p95,
        uptime,
        incident,
        ssl_expiry,
        *(_host_families(hosts) if hosts else ()),
    )
    lines = [line for family in families for line in family.render()]
    return "\n".join(lines) + "\n"
