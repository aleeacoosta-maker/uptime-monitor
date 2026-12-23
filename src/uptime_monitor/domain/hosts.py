"""Hosts: machines whose resources (CPU, RAM, disks, temperature) are read from Glances.

A service answers "does this URL respond?"; a host answers "how is this machine doing?". The
configuration objects are Pydantic models (user input); samples, state and summaries are frozen
dataclasses, like the rest of the domain.
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, model_validator

from uptime_monitor.domain.models import SERVICE_NAME_PATTERN, ServiceStatus

ENV_NAME_PATTERN = r"^[A-Za-z_][A-Za-z0-9_]{0,127}$"
MOUNT_POINT_PATTERN = r"^/[^\x00-\x1f]{0,255}$"

# Keys of the alerts a host can have open at the same time.
UNREACHABLE = "unreachable"
CPU = "cpu"
MEMORY = "memory"
TEMPERATURE = "temperature"
DISK_PREFIX = "disk:"


class HostLimits(BaseModel):
    """Alert thresholds of a host. ``null`` turns a limit off."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    cpu_percent: float | None = Field(default=90, gt=0, le=100)
    memory_percent: float | None = Field(default=90, gt=0, le=100)
    disk_percent: float | None = Field(default=90, gt=0, le=100)
    temperature_c: float | None = Field(default=80, gt=0, le=150)
    # Consecutive samples over a limit before alerting: a short CPU spike is not a problem.
    samples: int = Field(default=3, ge=1, le=100)


class HostConfig(BaseModel):
    """A machine running Glances in web server mode (``glances -w``, port 61208)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(pattern=SERVICE_NAME_PATTERN)
    url: HttpUrl
    interval_seconds: float = Field(default=30, ge=5, le=3_600)
    timeout_seconds: float = Field(default=5, gt=0, le=60)
    # Failed samples in a row before the host is reported as not responding.
    failure_threshold: int = Field(default=2, ge=1, le=100)
    username: str = Field(default="glances", min_length=1, max_length=128)
    # Name of the environment variable (or ``.env`` entry) that holds the Glances password.
    password_env: str | None = Field(default=None, pattern=ENV_NAME_PATTERN)
    # Mount points to show; empty = every real disk Glances reports.
    disks: tuple[str, ...] = Field(default=(), max_length=50)
    limits: HostLimits = Field(default_factory=HostLimits)

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.url.username or self.url.password:
            raise ValueError("the URL must not contain credentials: use password_env")
        for mount in self.disks:
            if not _is_mount_point(mount):
                raise ValueError(f"invalid mount point in 'disks': {mount!r}")
        return self


def _is_mount_point(value: str) -> bool:
    return re.fullmatch(MOUNT_POINT_PATTERN, value) is not None


@dataclass(frozen=True, slots=True)
class DiskUsage:
    mount: str
    device: str
    fs_type: str
    total_bytes: int
    used_bytes: int
    percent: float


@dataclass(frozen=True, slots=True)
class HostSample:
    """One reading of a host. ``reachable=False`` carries only ``error`` (and the time)."""

    host_name: str
    sampled_at: datetime
    reachable: bool
    error: str | None = None
    latency_ms: float | None = None
    hostname: str | None = None
    os_name: str | None = None
    uptime_seconds: float | None = None
    cpu_percent: float | None = None
    cpu_cores: int | None = None
    load_1m: float | None = None
    memory_percent: float | None = None
    memory_used_bytes: int | None = None
    memory_total_bytes: int | None = None
    temperature_c: float | None = None
    temperature_label: str | None = None
    disks: tuple[DiskUsage, ...] = ()


@dataclass(frozen=True, slots=True)
class HostAlertRecord:
    """An alert of a host that is still active (persisted, so restarts do not repeat it)."""

    host_name: str
    key: str
    started_at: datetime
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class HostState:
    """In-memory evaluator state for one host."""

    status: ServiceStatus = ServiceStatus.UNKNOWN
    consecutive_failures: int = 0
    first_failure_at: datetime | None = None
    down_since: datetime | None = None
    # Samples in a row over each limit, and the limit alerts already sent (key -> since).
    over_counts: Mapping[str, int] = field(default_factory=dict)
    active: Mapping[str, datetime] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class HostSummary:
    """Aggregated view of a host used by the API, the dashboard, the CLI and PhoneBox."""

    name: str
    url: str
    status: ServiceStatus
    limits: HostLimits
    last_sample: HostSample | None
    last_reading: HostSample | None  # latest reachable sample: what the host looked like
    availability_24h: float | None
    cpu_history: tuple[float | None, ...]
    memory_history: tuple[float | None, ...]
    alerts: tuple[HostAlertRecord, ...]
