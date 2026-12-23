"""Pure state machine that turns check results into state transitions and alerts.

No I/O, no clock: everything needed comes in through the arguments, so the rules are trivial
to unit test.

Rules:

* ``UNKNOWN`` (fresh start) becomes ``UP`` on the first success, silently.
* ``UP``/``UNKNOWN`` becomes ``DOWN`` after ``failure_threshold`` consecutive failed checks
  (each check already exhausted its own retries). One DOWN alert, nothing more while down.
* ``DOWN`` becomes ``UP`` after ``recovery_threshold`` consecutive successes, with a
  RECOVERED alert that carries the exact incident duration (first failure -> recovery).
* A certificate expiring in less than ``ssl_expiry_warning_days`` raises an SSL alert, at
  most once per cooldown window.
"""

from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from uptime_monitor.domain.models import (
    Alert,
    AlertKind,
    CheckResult,
    Incident,
    ServiceConfig,
    ServiceState,
    ServiceStatus,
    StateTransition,
)

_ONE_DAY = timedelta(days=1)


@dataclass(frozen=True, slots=True)
class Evaluation:
    state: ServiceState
    transition: StateTransition | None = None
    alerts: tuple[Alert, ...] = ()


def restored_state(
    open_incident_started_at: datetime | None, last_ssl_alert_at: datetime | None
) -> ServiceState:
    """Initial state after a restart, rebuilt from persisted data.

    A service with an open incident resumes as ``DOWN`` so it is neither re-alerted nor loses
    the real incident start time.
    """
    if open_incident_started_at is None:
        return ServiceState(last_ssl_alert_at=last_ssl_alert_at)
    return ServiceState(
        status=ServiceStatus.DOWN,
        down_since=open_incident_started_at,
        first_failure_at=open_incident_started_at,
        last_ssl_alert_at=last_ssl_alert_at,
    )


def derive_status(open_incident: Incident | None, last_check: CheckResult | None) -> ServiceStatus:
    """Status as seen from persisted data (used by the API and the CLI)."""
    if open_incident is not None:
        return ServiceStatus.DOWN
    if last_check is None:
        return ServiceStatus.UNKNOWN
    return ServiceStatus.UP


def evaluate(
    service: ServiceConfig,
    state: ServiceState,
    result: CheckResult,
    *,
    ssl_alert_cooldown: timedelta,
) -> Evaluation:
    """Apply ``result`` to ``state`` and return the new state plus anything to act on."""
    if result.success:
        new_state, transition, alert = _on_success(service, state, result)
    else:
        new_state, transition, alert = _on_failure(service, state, result)

    alerts = [alert] if alert is not None else []
    ssl_alert = _ssl_alert(service, new_state, result, ssl_alert_cooldown)
    if ssl_alert is not None:
        alerts.append(ssl_alert)
        new_state = replace(new_state, last_ssl_alert_at=result.checked_at)
    return Evaluation(state=new_state, transition=transition, alerts=tuple(alerts))


def _on_success(
    service: ServiceConfig, state: ServiceState, result: CheckResult
) -> tuple[ServiceState, StateTransition | None, Alert | None]:
    base = replace(
        state,
        consecutive_failures=0,
        consecutive_successes=state.consecutive_successes + 1,
        first_failure_at=None,
    )
    if state.status is ServiceStatus.UP:
        return base, None, None
    if state.status is ServiceStatus.UNKNOWN:
        transition = StateTransition(
            service_name=service.name,
            previous=ServiceStatus.UNKNOWN,
            current=ServiceStatus.UP,
            occurred_at=result.checked_at,
        )
        return replace(base, status=ServiceStatus.UP), transition, None
    if base.consecutive_successes < service.recovery_threshold:
        # Still DOWN: keep the incident start so the recovery duration stays exact.
        return replace(base, first_failure_at=state.first_failure_at), None, None

    down_since = state.down_since or result.checked_at
    duration = result.checked_at - down_since
    transition = StateTransition(
        service_name=service.name,
        previous=ServiceStatus.DOWN,
        current=ServiceStatus.UP,
        occurred_at=result.checked_at,
        incident_started_at=down_since,
        incident_duration=duration,
    )
    alert = Alert(
        kind=AlertKind.RECOVERED,
        service_name=service.name,
        url=result.url,
        occurred_at=result.checked_at,
        status_code=result.status_code,
        latency_ms=result.latency_ms,
        incident_duration=duration,
    )
    return replace(base, status=ServiceStatus.UP, down_since=None), transition, alert


def _on_failure(
    service: ServiceConfig, state: ServiceState, result: CheckResult
) -> tuple[ServiceState, StateTransition | None, Alert | None]:
    base = replace(
        state,
        consecutive_failures=state.consecutive_failures + 1,
        consecutive_successes=0,
        first_failure_at=state.first_failure_at or result.checked_at,
    )
    if state.status is ServiceStatus.DOWN:
        return base, None, None
    if base.consecutive_failures < service.failure_threshold:
        return base, None, None

    started_at = base.first_failure_at or result.checked_at
    transition = StateTransition(
        service_name=service.name,
        previous=state.status,
        current=ServiceStatus.DOWN,
        occurred_at=result.checked_at,
        reason=result.error,
        incident_started_at=started_at,
    )
    alert = Alert(
        kind=AlertKind.DOWN,
        service_name=service.name,
        url=result.url,
        occurred_at=result.checked_at,
        reason=result.error,
        status_code=result.status_code,
        latency_ms=result.latency_ms,
    )
    return replace(base, status=ServiceStatus.DOWN, down_since=started_at), transition, alert


def _ssl_alert(
    service: ServiceConfig,
    state: ServiceState,
    result: CheckResult,
    cooldown: timedelta,
) -> Alert | None:
    if service.ssl_expiry_warning_days == 0 or result.ssl_expires_at is None:
        return None
    remaining = result.ssl_expires_at - result.checked_at
    if remaining >= timedelta(days=service.ssl_expiry_warning_days):
        return None
    last_alert = state.last_ssl_alert_at
    if last_alert is not None and result.checked_at - last_alert < cooldown:
        return None
    return Alert(
        kind=AlertKind.SSL_EXPIRING,
        service_name=service.name,
        url=result.url,
        occurred_at=result.checked_at,
        ssl_expires_at=result.ssl_expires_at,
        ssl_days_left=remaining // _ONE_DAY,
    )
