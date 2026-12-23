"""Host evaluator: turns samples into state changes and alerts. Pure: no I/O, no clock.

* A host is reported as not responding after ``failure_threshold`` failed samples in a row,
  and as back once one sample succeeds. One alert per transition.
* CPU, RAM and temperature alert after ``limits.samples`` readings in a row over their limit
  (a short spike is normal); a disk alerts on the first reading, as it does not fluctuate.
* An alert is cleared only once the value falls clearly below the limit (hysteresis), so a
  value hovering around the threshold does not flood the channels.
"""

from collections.abc import Iterable
from dataclasses import dataclass, replace

from uptime_monitor.domain.hosts import (
    CPU,
    DISK_PREFIX,
    MEMORY,
    TEMPERATURE,
    UNREACHABLE,
    HostAlertRecord,
    HostConfig,
    HostSample,
    HostState,
)
from uptime_monitor.domain.models import Alert, AlertKind, ServiceStatus

# How far below its limit a value must fall before its alert is cleared.
HYSTERESIS = {CPU: 10.0, MEMORY: 5.0, TEMPERATURE: 5.0, DISK_PREFIX: 2.0}


def _hysteresis(key: str) -> float:
    return HYSTERESIS[DISK_PREFIX] if key.startswith(DISK_PREFIX) else HYSTERESIS[key]


@dataclass(frozen=True, slots=True)
class Reading:
    """A value of a sample compared with its limit."""

    key: str
    label: str
    value: float
    limit: float
    unit: str  # "%" or "°C"

    def _amount(self, value: float) -> str:
        return f"{value:.0f} {self.unit}"

    def over(self) -> str:
        preposition = "a" if self.unit == "°C" else "al"
        return (
            f"{self.label} {preposition} {self._amount(self.value)} "
            f"(límite {self._amount(self.limit)})"
        )

    def back(self) -> str:
        preposition = "a" if self.unit == "°C" else "al"
        return f"{self.label} vuelve {preposition} {self._amount(self.value)}"


def readings(host: HostConfig, sample: HostSample) -> list[Reading]:
    """The values of ``sample`` that have a limit configured."""
    limits = host.limits
    found: list[Reading] = []
    if limits.cpu_percent is not None and sample.cpu_percent is not None:
        found.append(Reading(CPU, "CPU", sample.cpu_percent, limits.cpu_percent, "%"))
    if limits.memory_percent is not None and sample.memory_percent is not None:
        found.append(Reading(MEMORY, "RAM", sample.memory_percent, limits.memory_percent, "%"))
    if limits.temperature_c is not None and sample.temperature_c is not None:
        found.append(
            Reading(TEMPERATURE, "Temperatura", sample.temperature_c, limits.temperature_c, "°C")
        )
    if limits.disk_percent is not None:
        found.extend(
            Reading(
                f"{DISK_PREFIX}{disk.mount}",
                f"Disco {disk.mount}",
                disk.percent,
                limits.disk_percent,
                "%",
            )
            for disk in sample.disks
        )
    return found


def _limit_enabled(host: HostConfig, key: str) -> bool:
    limits = host.limits
    if key.startswith(DISK_PREFIX):
        mount = key.removeprefix(DISK_PREFIX)
        return limits.disk_percent is not None and (not host.disks or mount in host.disks)
    return {
        CPU: limits.cpu_percent,
        MEMORY: limits.memory_percent,
        TEMPERATURE: limits.temperature_c,
    }.get(key) is not None


@dataclass(frozen=True, slots=True)
class HostEvaluation:
    state: HostState
    alerts: tuple[Alert, ...] = ()
    opened: tuple[HostAlertRecord, ...] = ()  # alerts to persist as active
    closed: tuple[str, ...] = ()  # keys of the alerts that are no longer active


def evaluate_host(host: HostConfig, state: HostState, sample: HostSample) -> HostEvaluation:
    now = sample.sampled_at
    url = str(host.url)

    if not sample.reachable:
        failures = state.consecutive_failures + 1
        first = state.first_failure_at or now
        failing = replace(state, consecutive_failures=failures, first_failure_at=first)
        if state.status is ServiceStatus.DOWN or failures < host.failure_threshold:
            return HostEvaluation(state=failing)
        reason = sample.error or "Sin respuesta"
        return HostEvaluation(
            state=replace(failing, status=ServiceStatus.DOWN, down_since=first),
            alerts=(Alert(AlertKind.HOST_DOWN, host.name, url, now, reason=reason),),
            opened=(HostAlertRecord(host.name, UNREACHABLE, first, reason),),
        )

    alerts: list[Alert] = []
    opened: list[HostAlertRecord] = []
    closed: list[str] = []
    if state.status is ServiceStatus.DOWN:
        since = state.down_since or now
        alerts.append(
            Alert(AlertKind.HOST_RECOVERED, host.name, url, now, incident_duration=now - since)
        )
        closed.append(UNREACHABLE)

    counts: dict[str, int] = {}
    active = dict(state.active)
    for reading in readings(host, sample):
        key = reading.key
        if reading.value >= reading.limit:
            counts[key] = state.over_counts.get(key, 0) + 1
            needed = 1 if key.startswith(DISK_PREFIX) else host.limits.samples
            if key not in active and counts[key] >= needed:
                active[key] = now
                reason = reading.over()
                alerts.append(Alert(AlertKind.HOST_LIMIT, host.name, url, now, reason=reason))
                opened.append(HostAlertRecord(host.name, key, now, reason))
        elif key in active and reading.value <= reading.limit - _hysteresis(key):
            since = active.pop(key)
            alerts.append(
                Alert(
                    AlertKind.HOST_LIMIT_CLEARED,
                    host.name,
                    url,
                    now,
                    reason=reading.back(),
                    incident_duration=now - since,
                )
            )
            closed.append(key)
    for key in [key for key in active if not _limit_enabled(host, key)]:
        del active[key]  # its limit was turned off in config.yaml: close it quietly
        closed.append(key)

    return HostEvaluation(
        state=HostState(status=ServiceStatus.UP, over_counts=counts, active=active),
        alerts=tuple(alerts),
        opened=tuple(opened),
        closed=tuple(closed),
    )


def restored_host_state(records: Iterable[HostAlertRecord]) -> HostState:
    """Rebuild a host's state from its persisted active alerts (after a restart)."""
    records = list(records)
    down = next((record for record in records if record.key == UNREACHABLE), None)
    active = {record.key: record.started_at for record in records if record.key != UNREACHABLE}
    if down is None:
        return HostState(active=active)
    return HostState(
        status=ServiceStatus.DOWN,
        first_failure_at=down.started_at,
        down_since=down.started_at,
        active=active,
    )


def derive_host_status(
    last_reading: HostSample | None, alerts: Iterable[HostAlertRecord]
) -> ServiceStatus:
    """Status from stored data: ``last_reading`` is the latest sample *with* data.

    DOWN once "not responding" was confirmed; UNKNOWN until the host has answered once (failed
    attempts below the threshold prove nothing yet); UP otherwise, as with services.
    """
    if any(record.key == UNREACHABLE for record in alerts):
        return ServiceStatus.DOWN
    if last_reading is None:
        return ServiceStatus.UNKNOWN
    return ServiceStatus.UP
