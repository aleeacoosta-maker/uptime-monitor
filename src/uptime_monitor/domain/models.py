"""Domain models.

Configuration objects are Pydantic models (they are validated from user input); runtime
objects are frozen dataclasses (cheap, immutable and free of I/O concerns).
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, model_validator

SERVICE_NAME_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9 _.\-]{0,63}$"

HttpStatusCode = Annotated[int, Field(ge=100, le=599)]


def utc_now() -> datetime:
    """Current time as a timezone-aware UTC datetime."""
    return datetime.now(UTC)


class ServiceStatus(StrEnum):
    UP = "up"
    DOWN = "down"
    UNKNOWN = "unknown"


class AlertKind(StrEnum):
    DOWN = "down"
    RECOVERED = "recovered"
    SSL_EXPIRING = "ssl_expiring"
    # Hosts (resources read from Glances): ``service_name`` holds the host name.
    HOST_DOWN = "host_down"
    HOST_RECOVERED = "host_recovered"
    HOST_LIMIT = "host_limit"
    HOST_LIMIT_CLEARED = "host_limit_cleared"


class CheckPolicy(BaseModel):
    """Check settings shared by every service. Can be set globally under ``defaults``."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    interval_seconds: float = Field(default=60, ge=5, le=86_400)
    timeout_seconds: float = Field(default=10, gt=0, le=120)
    retries: int = Field(default=2, ge=0, le=10)
    backoff_base_seconds: float = Field(default=0.5, ge=0, le=60)
    failure_threshold: int = Field(default=1, ge=1, le=100)
    recovery_threshold: int = Field(default=1, ge=1, le=100)
    expected_status: tuple[HttpStatusCode, ...] = Field(default=(200,), min_length=1)
    follow_redirects: bool = True
    ssl_expiry_warning_days: int = Field(default=14, ge=0, le=365)


class ServiceConfig(CheckPolicy):
    """A monitored HTTP(S) endpoint with its fully resolved check policy."""

    name: str = Field(pattern=SERVICE_NAME_PATTERN)
    url: HttpUrl
    method: Literal["GET", "HEAD"] = "GET"
    keyword: str | None = Field(default=None, min_length=1, max_length=1024)
    headers: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _keyword_requires_body(self) -> Self:
        if self.keyword is not None and self.method == "HEAD":
            raise ValueError("'keyword' requires method GET: HEAD responses have no body")
        return self


@dataclass(frozen=True, slots=True)
class CheckResult:
    """Outcome of one check (after retries) against a service."""

    service_name: str
    url: str
    success: bool
    checked_at: datetime
    status_code: int | None = None
    latency_ms: float | None = None
    error: str | None = None
    ssl_expires_at: datetime | None = None
    attempts: int = 1


@dataclass(frozen=True, slots=True)
class Incident:
    """A period during which a service was confirmed DOWN."""

    id: int
    service_name: str
    started_at: datetime
    reason: str | None = None
    ended_at: datetime | None = None

    @property
    def is_open(self) -> bool:
        return self.ended_at is None

    def duration(self, now: datetime) -> timedelta:
        return (self.ended_at or now) - self.started_at


@dataclass(frozen=True, slots=True)
class StateTransition:
    """A change of :class:`ServiceStatus` decided by the evaluator."""

    service_name: str
    previous: ServiceStatus
    current: ServiceStatus
    occurred_at: datetime
    reason: str | None = None
    incident_started_at: datetime | None = None
    incident_duration: timedelta | None = None


@dataclass(frozen=True, slots=True)
class ServiceState:
    """In-memory evaluator state for one service."""

    status: ServiceStatus = ServiceStatus.UNKNOWN
    consecutive_failures: int = 0
    consecutive_successes: int = 0
    first_failure_at: datetime | None = None
    down_since: datetime | None = None
    last_ssl_alert_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class Alert:
    """Something worth notifying a human about."""

    kind: AlertKind
    service_name: str
    url: str
    occurred_at: datetime
    reason: str | None = None
    status_code: int | None = None
    latency_ms: float | None = None
    incident_duration: timedelta | None = None
    ssl_expires_at: datetime | None = None
    ssl_days_left: int | None = None


@dataclass(frozen=True, slots=True)
class LatencyStats:
    avg_ms: float | None
    p95_ms: float | None
    samples: int


@dataclass(frozen=True, slots=True)
class ServiceSummary:
    """Aggregated view of a service used by the API, the dashboard and the CLI."""

    name: str
    url: str
    status: ServiceStatus
    last_check: CheckResult | None
    uptime_24h: float | None
    uptime_7d: float | None
    uptime_30d: float | None
    latency_24h: LatencyStats
    ssl_expires_at: datetime | None
    open_incident: Incident | None
    hourly_uptime: tuple[float | None, ...]
    recent_latencies: tuple[float | None, ...]
