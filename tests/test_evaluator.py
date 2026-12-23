"""Unit tests for the pure state machine (no I/O, no mocks)."""

from datetime import timedelta

import pytest

from tests.factories import T0, make_result, make_service
from uptime_monitor.core.evaluator import Evaluation, derive_status, evaluate, restored_state
from uptime_monitor.domain.models import (
    AlertKind,
    CheckResult,
    Incident,
    ServiceConfig,
    ServiceState,
    ServiceStatus,
)

COOLDOWN = timedelta(hours=24)
MINUTE = timedelta(minutes=1)


def run(
    service: ServiceConfig, results: list[CheckResult], state: ServiceState | None = None
) -> list[Evaluation]:
    """Feed ``results`` in order; return every evaluation."""
    current = state or ServiceState()
    evaluations: list[Evaluation] = []
    for result in results:
        evaluation = evaluate(service, current, result, ssl_alert_cooldown=COOLDOWN)
        current = evaluation.state
        evaluations.append(evaluation)
    return evaluations


# ------------------------------------------------------------------ UNKNOWN -> UP


def test_first_success_marks_up_silently() -> None:
    (evaluation,) = run(make_service(), [make_result(success=True)])

    assert evaluation.state.status is ServiceStatus.UP
    assert evaluation.transition is not None
    assert evaluation.transition.previous is ServiceStatus.UNKNOWN
    assert evaluation.alerts == ()


def test_steady_up_produces_no_transitions() -> None:
    evaluations = run(make_service(), [make_result(at=T0 + i * MINUTE) for i in range(3)])

    assert [e.transition for e in evaluations[1:]] == [None, None]
    assert all(e.alerts == () for e in evaluations)


# ------------------------------------------------------------------ UP -> DOWN


def test_failure_marks_down_with_detailed_alert() -> None:
    service = make_service(failure_threshold=1)
    failure = make_result(success=False, at=T0 + MINUTE, status_code=503, latency_ms=87.5)

    _, down = run(service, [make_result(at=T0), failure])

    assert down.state.status is ServiceStatus.DOWN
    assert down.transition is not None
    assert down.transition.previous is ServiceStatus.UP
    assert down.transition.incident_started_at == T0 + MINUTE
    (alert,) = down.alerts
    assert alert.kind is AlertKind.DOWN
    assert alert.url == failure.url
    assert alert.reason == failure.error
    assert alert.status_code == 503
    assert alert.latency_ms == 87.5
    assert alert.occurred_at == T0 + MINUTE


def test_failure_threshold_requires_consecutive_failures() -> None:
    service = make_service(failure_threshold=3)
    results = [make_result(at=T0)] + [
        make_result(success=False, at=T0 + i * MINUTE) for i in range(1, 4)
    ]

    evaluations = run(service, results)

    assert [e.state.status for e in evaluations] == [
        ServiceStatus.UP,
        ServiceStatus.UP,
        ServiceStatus.UP,
        ServiceStatus.DOWN,
    ]
    assert [len(e.alerts) for e in evaluations] == [0, 0, 0, 1]
    # The incident starts at the first failure of the streak, not when it was confirmed.
    assert evaluations[-1].state.down_since == T0 + MINUTE


def test_success_resets_failure_streak_to_avoid_false_positives() -> None:
    service = make_service(failure_threshold=2)
    flapping = [
        make_result(success=False, at=T0),
        make_result(success=True, at=T0 + MINUTE),
        make_result(success=False, at=T0 + 2 * MINUTE),
        make_result(success=True, at=T0 + 3 * MINUTE),
    ]

    evaluations = run(service, flapping, ServiceState(status=ServiceStatus.UP))

    assert all(e.state.status is ServiceStatus.UP for e in evaluations)
    assert all(e.alerts == () for e in evaluations)


def test_service_down_at_startup_is_alerted() -> None:
    (evaluation,) = run(make_service(), [make_result(success=False)])

    assert evaluation.state.status is ServiceStatus.DOWN
    assert evaluation.transition is not None
    assert evaluation.transition.previous is ServiceStatus.UNKNOWN
    assert [a.kind for a in evaluation.alerts] == [AlertKind.DOWN]


def test_no_alert_spam_while_down() -> None:
    results = [make_result(success=False, at=T0 + i * MINUTE) for i in range(5)]

    evaluations = run(make_service(), results)

    assert sum(len(e.alerts) for e in evaluations) == 1
    assert [e.transition is not None for e in evaluations] == [True, False, False, False, False]
    assert evaluations[-1].state.consecutive_failures == 5


# ------------------------------------------------------------------ DOWN -> UP


def test_recovery_alert_carries_exact_incident_duration() -> None:
    results = [
        make_result(success=False, at=T0),
        make_result(success=False, at=T0 + 3 * MINUTE),
        make_result(success=True, at=T0 + timedelta(minutes=7, seconds=30)),
    ]

    *_, recovered = run(make_service(), results)

    assert recovered.state.status is ServiceStatus.UP
    assert recovered.state.down_since is None
    assert recovered.transition is not None
    assert recovered.transition.previous is ServiceStatus.DOWN
    (alert,) = recovered.alerts
    assert alert.kind is AlertKind.RECOVERED
    assert alert.incident_duration == timedelta(minutes=7, seconds=30)
    assert recovered.transition.incident_duration == alert.incident_duration


def test_recovery_threshold_requires_consecutive_successes() -> None:
    service = make_service(recovery_threshold=2)
    results = [
        make_result(success=False, at=T0),
        make_result(success=True, at=T0 + MINUTE),
        make_result(success=False, at=T0 + 2 * MINUTE),
        make_result(success=True, at=T0 + 3 * MINUTE),
        make_result(success=True, at=T0 + 4 * MINUTE),
    ]

    evaluations = run(service, results)

    assert [e.state.status for e in evaluations] == [ServiceStatus.DOWN] * 4 + [ServiceStatus.UP]
    *_, recovered = evaluations
    (alert,) = recovered.alerts
    # Duration is measured from the original failure, despite the intermediate success.
    assert alert.incident_duration == 4 * MINUTE


def test_full_cycle_up_down_up() -> None:
    results = [
        make_result(at=T0),
        make_result(success=False, at=T0 + MINUTE),
        make_result(success=False, at=T0 + 2 * MINUTE),
        make_result(at=T0 + 3 * MINUTE),
        make_result(at=T0 + 4 * MINUTE),
    ]

    evaluations = run(make_service(), results)

    kinds = [alert.kind for e in evaluations for alert in e.alerts]
    assert kinds == [AlertKind.DOWN, AlertKind.RECOVERED]
    assert evaluations[-1].state == ServiceState(status=ServiceStatus.UP, consecutive_successes=2)


# ------------------------------------------------------------------ restart


def test_restored_state_resumes_open_incident() -> None:
    state = restored_state(open_incident_started_at=T0, last_ssl_alert_at=None)

    assert state.status is ServiceStatus.DOWN
    evaluations = run(
        make_service(),
        [make_result(success=False, at=T0 + MINUTE), make_result(at=T0 + 10 * MINUTE)],
        state,
    )

    kinds = [alert.kind for e in evaluations for alert in e.alerts]
    assert kinds == [AlertKind.RECOVERED]  # no duplicated DOWN alert after a restart
    assert evaluations[-1].alerts[0].incident_duration == 10 * MINUTE


def test_restored_state_without_incident_starts_unknown() -> None:
    state = restored_state(open_incident_started_at=None, last_ssl_alert_at=T0)

    assert state.status is ServiceStatus.UNKNOWN
    assert state.last_ssl_alert_at == T0


@pytest.mark.parametrize(
    ("incident", "last_check", "expected"),
    [
        (None, None, ServiceStatus.UNKNOWN),
        (None, make_result(), ServiceStatus.UP),
        (Incident(id=1, service_name="api", started_at=T0), make_result(), ServiceStatus.DOWN),
    ],
)
def test_derive_status(
    incident: Incident | None, last_check: CheckResult | None, expected: ServiceStatus
) -> None:
    assert derive_status(incident, last_check) is expected


# ------------------------------------------------------------------ SSL


def test_ssl_expiring_soon_raises_alert() -> None:
    result = make_result(at=T0, ssl_expires_at=T0 + timedelta(days=5, hours=3))

    (evaluation,) = run(make_service(ssl_expiry_warning_days=14), [result])

    (alert,) = evaluation.alerts
    assert alert.kind is AlertKind.SSL_EXPIRING
    assert alert.ssl_days_left == 5
    assert alert.ssl_expires_at == result.ssl_expires_at
    assert evaluation.state.last_ssl_alert_at == T0


def test_ssl_alert_respects_cooldown() -> None:
    expires = T0 + timedelta(days=5)
    results = [
        make_result(at=T0, ssl_expires_at=expires),
        make_result(at=T0 + timedelta(hours=23), ssl_expires_at=expires),
        make_result(at=T0 + timedelta(hours=24), ssl_expires_at=expires),
    ]

    evaluations = run(make_service(), results)

    assert [len(e.alerts) for e in evaluations] == [1, 0, 1]


@pytest.mark.parametrize(
    ("warning_days", "expires_in"),
    [
        (14, timedelta(days=30)),  # far from expiry
        (14, timedelta(days=14)),  # exactly on the threshold
        (0, timedelta(days=1)),  # SSL alerts disabled
    ],
)
def test_no_ssl_alert(warning_days: int, expires_in: timedelta) -> None:
    result = make_result(at=T0, ssl_expires_at=T0 + expires_in)

    (evaluation,) = run(make_service(ssl_expiry_warning_days=warning_days), [result])

    assert evaluation.alerts == ()


def test_ssl_alert_can_accompany_recovery() -> None:
    results = [
        make_result(success=False, at=T0),
        make_result(at=T0 + MINUTE, ssl_expires_at=T0 + timedelta(days=2)),
    ]

    *_, last = run(make_service(), results)

    assert [alert.kind for alert in last.alerts] == [AlertKind.RECOVERED, AlertKind.SSL_EXPIRING]
