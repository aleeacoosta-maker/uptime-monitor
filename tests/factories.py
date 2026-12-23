"""Test data builders and test doubles shared by the suite."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from uptime_monitor.domain.hosts import DiskUsage, HostConfig, HostSample
from uptime_monitor.domain.models import Alert, AlertKind, CheckResult, ServiceConfig
from uptime_monitor.notifications.base import Notifier

PROJECT_ROOT = Path(__file__).resolve().parents[1]
T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
URL = "https://api.example.com/health"


def make_service(**overrides: Any) -> ServiceConfig:
    data: dict[str, Any] = {"name": "api", "url": URL, "retries": 0, "backoff_base_seconds": 0}
    return ServiceConfig.model_validate(data | overrides)


def make_result(
    *,
    success: bool = True,
    at: datetime = T0,
    service_name: str = "api",
    status_code: int | None = 200,
    latency_ms: float | None = 120.0,
    error: str | None = None,
    ssl_expires_at: datetime | None = None,
) -> CheckResult:
    return CheckResult(
        service_name=service_name,
        url=URL,
        success=success,
        checked_at=at,
        status_code=status_code,
        latency_ms=latency_ms,
        error=error if success else (error or "HTTP 503 inesperado (esperado: 200)"),
        ssl_expires_at=ssl_expires_at,
    )


def make_alert(kind: AlertKind = AlertKind.DOWN, **overrides: Any) -> Alert:
    defaults: dict[str, Any] = {
        "kind": kind,
        "service_name": "api",
        "url": URL,
        "occurred_at": T0,
        "reason": "HTTP 503 inesperado (esperado: 200)",
        "status_code": 503,
        "latency_ms": 123.4,
    }
    if kind is AlertKind.RECOVERED:
        defaults |= {
            "reason": None,
            "status_code": 200,
            "incident_duration": timedelta(minutes=5, seconds=3),
        }
    if kind is AlertKind.SSL_EXPIRING:
        defaults |= {
            "reason": None,
            "status_code": None,
            "latency_ms": None,
            "ssl_expires_at": T0 + timedelta(days=7),
            "ssl_days_left": 7,
        }
    return Alert(**(defaults | overrides))


GLANCES_URL = "http://192.168.1.50:61208"
GIB = 1024**3


def make_host(**overrides: Any) -> HostConfig:
    data: dict[str, Any] = {"name": "zimablade", "url": GLANCES_URL}
    return HostConfig.model_validate(data | overrides)


def glances_v4_documents(**overrides: Any) -> dict[str, Any]:
    """Plugin documents as Glances 4 serves them (shape of the CasaOS/ZimaOS app)."""
    documents: dict[str, Any] = {
        "cpu": {"total": 12.5, "user": 8.0, "system": 3.1, "idle": 87.5, "cpucore": 4},
        "mem": {"total": 16 * GIB, "available": 10 * GIB, "percent": 37.5, "used": 6 * GIB},
        "fs": [
            # Inside Docker: the container's "/" and the host disk behind /etc/hosts are the
            # same filesystem; /dev/shm is not a disk.
            {
                "device_name": "overlay",
                "fs_type": "overlay",
                "mnt_point": "/",
                "size": 250 * GIB,
                "used": 50 * GIB,
                "free": 200 * GIB,
                "percent": 20.0,
            },
            {
                "device_name": "/dev/sda2",
                "fs_type": "ext4",
                "mnt_point": "/etc/hosts",
                "size": 250 * GIB,
                "used": 50 * GIB,
                "free": 200 * GIB,
                "percent": 20.0,
            },
            {
                "device_name": "/dev/sdb1",
                "fs_type": "ext4",
                "mnt_point": "/mnt/data",
                "size": 2000 * GIB,
                "used": 1500 * GIB,
                "free": 500 * GIB,
                "percent": 75.0,
            },
            {
                "device_name": "shm",
                "fs_type": "tmpfs",
                "mnt_point": "/media/ram",
                "size": GIB,
                "used": 0,
                "free": GIB,
                "percent": 0.0,
            },
        ],
        "sensors": [
            {
                "label": "Package id 0",
                "value": 52,
                "warning": 80,
                "critical": 100,
                "unit": "C",
                "type": "temperature_core",
            },
            {"label": "Core 0", "value": 49, "unit": "C", "type": "temperature_core"},
            {"label": "nvme0", "value": 41, "unit": "C", "type": "temperature_hdd"},
            {"label": "fan1", "value": 1200, "unit": "R", "type": "fan_speed"},
        ],
        "load": {"min1": 0.52, "min5": 0.4, "min15": 0.3, "cpucore": 4},
        "uptime": "3 days, 4:05:06",
        "system": {
            "os_name": "Linux",
            "hostname": "3f2a9c1b7d4e",
            "platform": "64bit",
            "linux_distro": "Alpine Linux 3.19",
            "os_version": "6.1.0",
            "hr_name": "Alpine Linux 3.19 64bit",
        },
    }
    return documents | overrides


def mock_glances(
    router: Any,
    documents: dict[str, Any] | None = None,
    *,
    version: int = 4,
    url: str = GLANCES_URL,
) -> dict[str, Any]:
    """Serve ``documents`` under ``/api/<version>/`` with a respx router; returns the routes."""
    docs = glances_v4_documents() if documents is None else documents
    return {
        name: router.get(f"{url}/api/{version}/{name}").mock(
            return_value=httpx.Response(200, json=document)
        )
        for name, document in docs.items()
    }


def make_host_sample(**overrides: Any) -> HostSample:
    data: dict[str, Any] = {
        "host_name": "zimablade",
        "sampled_at": T0,
        "reachable": True,
        "latency_ms": 42.0,
        "os_name": "ZimaOS 1.3",
        "uptime_seconds": 3600.0,
        "cpu_percent": 12.5,
        "cpu_cores": 4,
        "load_1m": 0.5,
        "memory_percent": 37.5,
        "memory_used_bytes": 6 * GIB,
        "memory_total_bytes": 16 * GIB,
        "temperature_c": 52.0,
        "temperature_label": "Package id 0",
        "disks": (DiskUsage("/", "/dev/sda2", "ext4", 250 * GIB, 50 * GIB, 20.0),),
    }
    if overrides.get("reachable") is False:
        data = {key: data[key] for key in ("host_name", "sampled_at")} | {"error": "Sin respuesta"}
    return HostSample(**(data | overrides))


class RecordingNotifier(Notifier):
    name = "recording"

    def __init__(self) -> None:
        self.sent: list[Alert] = []

    async def send(self, alert: Alert) -> None:
        self.sent.append(alert)


class SleepRecorder:
    """Replaces ``asyncio.sleep`` in the checker: records backoff delays, waits for nothing."""

    def __init__(self) -> None:
        self.delays: list[float] = []

    async def __call__(self, delay: float) -> None:
        self.delays.append(delay)
