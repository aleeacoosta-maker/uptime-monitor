"""Host evaluator: not responding / back, limits with consecutive samples and hysteresis."""

from datetime import timedelta

from tests.factories import GIB, T0, make_host, make_host_sample
from uptime_monitor.core.host_evaluator import (
    HostEvaluation,
    derive_host_status,
    evaluate_host,
    restored_host_state,
)
from uptime_monitor.domain.hosts import (
    DiskUsage,
    HostAlertRecord,
    HostConfig,
    HostSample,
    HostState,
)
from uptime_monitor.domain.models import AlertKind, ServiceStatus
from uptime_monitor.notifications.formatting import build_message

MINUTE = timedelta(minutes=1)


def run(host: HostConfig, samples: list[HostSample]) -> list[HostEvaluation]:
    state = HostState()
    evaluations = []
    for sample in samples:
        evaluation = evaluate_host(host, state, sample)
        state = evaluation.state
        evaluations.append(evaluation)
    return evaluations


def kinds(evaluation: HostEvaluation) -> list[AlertKind]:
    return [alert.kind for alert in evaluation.alerts]


def test_not_responding_after_the_threshold_and_back() -> None:
    host = make_host(failure_threshold=2)
    first, second, third, back = run(
        host,
        [
            make_host_sample(reachable=False, sampled_at=T0, error="No responde"),
            make_host_sample(reachable=False, sampled_at=T0 + MINUTE, error="No responde"),
            make_host_sample(reachable=False, sampled_at=T0 + 2 * MINUTE),
            make_host_sample(sampled_at=T0 + 10 * MINUTE),
        ],
    )

    assert kinds(first) == []
    assert first.state.status is ServiceStatus.UNKNOWN
    assert kinds(second) == [AlertKind.HOST_DOWN]
    assert second.alerts[0].reason == "No responde"
    assert second.opened == (HostAlertRecord("zimablade", "unreachable", T0, "No responde"),)
    assert second.state.down_since == T0  # from the first failure, not the confirmation
    assert kinds(third) == []  # one alert per transition
    assert kinds(back) == [AlertKind.HOST_RECOVERED]
    assert back.alerts[0].incident_duration == 10 * MINUTE
    assert back.closed == ("unreachable",)
    assert back.state == HostState(status=ServiceStatus.UP)


def test_a_single_failure_is_forgotten() -> None:
    host = make_host(failure_threshold=2)
    evaluations = run(
        host,
        [
            make_host_sample(reachable=False),
            make_host_sample(sampled_at=T0 + MINUTE),
            make_host_sample(reachable=False, sampled_at=T0 + 2 * MINUTE),
        ],
    )

    assert all(kinds(evaluation) == [] for evaluation in evaluations)
    assert evaluations[-1].state.consecutive_failures == 1


def test_cpu_alerts_after_consecutive_samples_and_clears_with_margin() -> None:
    host = make_host(limits={"cpu_percent": 90, "samples": 3})
    values = [95, 97, 50, 95, 96, 99, 98, 85, 79]
    evaluations = run(
        host,
        [make_host_sample(cpu_percent=v, sampled_at=T0 + i * MINUTE) for i, v in enumerate(values)],
    )

    alerts = [(i, kinds(e)) for i, e in enumerate(evaluations) if e.alerts]
    # 95, 97 then a dip: no alert. Three in a row from index 3: alert at index 5, once.
    # 85 is still within the 10-point margin; 79 clears it.
    assert alerts == [(5, [AlertKind.HOST_LIMIT]), (8, [AlertKind.HOST_LIMIT_CLEARED])]
    assert evaluations[5].alerts[0].reason == "CPU al 99 % (límite 90 %)"
    assert evaluations[5].opened[0].key == "cpu"
    cleared = evaluations[8].alerts[0]
    assert cleared.reason == "CPU vuelve al 79 %"
    assert cleared.incident_duration == 3 * MINUTE
    assert evaluations[8].closed == ("cpu",)


def test_a_full_disk_alerts_at_once_and_each_disk_separately() -> None:
    host = make_host()
    full = DiskUsage("/mnt/data", "/dev/sdb1", "ext4", 2000 * GIB, 1900 * GIB, 95.0)
    fine = DiskUsage("/", "/dev/sda2", "ext4", 250 * GIB, 50 * GIB, 20.0)
    freed = DiskUsage("/mnt/data", "/dev/sdb1", "ext4", 2000 * GIB, 1760 * GIB, 88.0)

    alert, still, cleared = run(
        host,
        [
            make_host_sample(disks=(fine, full)),
            make_host_sample(disks=(fine, full), sampled_at=T0 + MINUTE),
            make_host_sample(disks=(fine, freed), sampled_at=T0 + 2 * MINUTE),
        ],
    )

    assert [a.reason for a in alert.alerts] == ["Disco /mnt/data al 95 % (límite 90 %)"]
    assert alert.opened[0].key == "disk:/mnt/data"
    assert kinds(still) == []
    assert [a.reason for a in cleared.alerts] == ["Disco /mnt/data vuelve al 88 %"]


def test_temperature_and_memory_limits() -> None:
    host = make_host(limits={"samples": 1, "temperature_c": 80, "memory_percent": 90})

    (evaluation,) = run(host, [make_host_sample(temperature_c=86.4, memory_percent=93.0)])

    assert sorted(a.reason or "" for a in evaluation.alerts) == [
        "RAM al 93 % (límite 90 %)",
        "Temperatura a 86 °C (límite 80 °C)",
    ]


def test_disabled_limits_never_alert_and_close_quietly() -> None:
    host = make_host(limits={"cpu_percent": None, "samples": 1})
    state = HostState(status=ServiceStatus.UP, active={"cpu": T0})

    evaluation = evaluate_host(host, state, make_host_sample(cpu_percent=100.0))

    assert evaluation.alerts == ()
    assert evaluation.closed == ("cpu",)
    assert evaluation.state.active == {}


def test_missing_values_keep_open_alerts() -> None:
    host = make_host()
    state = HostState(status=ServiceStatus.UP, active={"temperature": T0})

    evaluation = evaluate_host(host, state, make_host_sample(temperature_c=None))

    assert evaluation.state.active == {"temperature": T0}
    assert evaluation.alerts == ()


def test_state_restored_from_open_alerts() -> None:
    records = [
        HostAlertRecord("zimablade", "unreachable", T0, "No responde"),
        HostAlertRecord("zimablade", "disk:/", T0 - MINUTE, "Disco / al 95 %"),
    ]

    state = restored_host_state(records)

    assert state.status is ServiceStatus.DOWN
    assert state.down_since == T0
    assert state.active == {"disk:/": T0 - MINUTE}
    assert restored_host_state([]) == HostState()
    # Back after the restart: one recovery alert, and the disk alert is not repeated.
    host = make_host()
    full = DiskUsage("/", "/dev/sda2", "ext4", 100, 95, 95.0)
    evaluation = evaluate_host(host, state, make_host_sample(disks=(full,), sampled_at=T0 + MINUTE))
    assert kinds(evaluation) == [AlertKind.HOST_RECOVERED]


def test_derived_status() -> None:
    down = [HostAlertRecord("zimablade", "unreachable", T0)]
    assert derive_host_status(None, []) is ServiceStatus.UNKNOWN  # never answered yet
    assert derive_host_status(make_host_sample(), []) is ServiceStatus.UP
    assert derive_host_status(make_host_sample(), down) is ServiceStatus.DOWN
    assert derive_host_status(None, down) is ServiceStatus.DOWN


def test_host_alert_messages() -> None:
    host = make_host(failure_threshold=1, limits={"samples": 1})
    down, back = run(
        host,
        [
            make_host_sample(reachable=False, error="Sin respuesta en 5 s"),
            make_host_sample(sampled_at=T0 + timedelta(minutes=3), cpu_percent=95.0),
        ],
    )

    message = build_message(down.alerts[0])
    assert message.title == "🔴 zimablade no responde"
    assert ("Motivo", "Sin respuesta en 5 s") in [(f.name, f.value) for f in message.fields]
    assert ("Glances", "http://192.168.1.50:61208/") in [(f.name, f.value) for f in message.fields]
    recovered, limit = (build_message(alert) for alert in back.alerts)
    assert recovered.title == "🟢 zimablade vuelve a responder"
    assert recovered.summary == "zimablade vuelve a enviar datos tras 3m 0s sin respuesta."
    assert limit.title == "🟠 zimablade: CPU al 95 % (límite 90 %)"
    cleared = evaluate_host(host, back.state, make_host_sample(cpu_percent=10.0)).alerts[0]
    assert build_message(cleared).title == "🟢 zimablade: CPU vuelve al 10 %"
