"""Hosts end to end: config.yaml, secrets, CLI, monitor loop, API, metrics and PhoneBox."""

import asyncio
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from tests.factories import (
    GLANCES_URL,
    T0,
    RecordingNotifier,
    SleepRecorder,
    make_host_sample,
    mock_glances,
)
from uptime_monitor.api.app import create_app
from uptime_monitor.api.metrics import render_metrics
from uptime_monitor.catalog import ServiceCatalog
from uptime_monitor.cli import EXIT_CONFIG_ERROR, EXIT_OK, main
from uptime_monitor.config import AppConfig, ConfigError, load_config, missing_secrets, read_secret
from uptime_monitor.core.checker import HttpChecker
from uptime_monitor.core.glances import GlancesClient
from uptime_monitor.core.reporting import build_host_summaries
from uptime_monitor.domain.hosts import HostAlertRecord
from uptime_monitor.domain.models import AlertKind, ServiceStatus
from uptime_monitor.integrations.phonebox import build_payload
from uptime_monitor.notifications.dispatcher import NotificationDispatcher
from uptime_monitor.scheduler import Monitor
from uptime_monitor.storage.repository import SQLiteRepository

HOSTS_YAML = f"""
services: []
hosts:
  - name: zimablade
    url: {GLANCES_URL}
    interval_seconds: 30
    limits:
      disk_percent: 80
      temperature_c: null
"""


@pytest.fixture(autouse=True)
def _wide_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COLUMNS", "200")


def write_config(tmp_path: Path, text: str = HOSTS_YAML) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    return path


# ------------------------------------------------------------------------------------ config


def test_hosts_in_config_yaml(tmp_path: Path) -> None:
    config = load_config(write_config(tmp_path))

    (host,) = config.hosts
    assert (host.name, str(host.url), host.interval_seconds) == ("zimablade", f"{GLANCES_URL}/", 30)
    assert (host.limits.disk_percent, host.limits.temperature_c) == (80, None)
    assert host.limits.cpu_percent == 90  # defaults
    assert (host.timeout_seconds, host.failure_threshold, host.username) == (5, 2, "glances")
    assert load_config(write_config(tmp_path, "hosts:\n")).hosts == ()


@pytest.mark.parametrize(
    ("hosts", "message"),
    [
        ('[{name: a, url: "http://user:pw@nas:61208"}]', "must not contain credentials"),
        ("[{name: a, url: http://nas:61208}, {name: A, url: http://b:61208}]", "duplicate host"),
        ("[{name: a, url: http://nas:61208, disks: [data]}]", "invalid mount point"),
        ("[{name: a, url: http://nas:61208, limits: {cpu_percent: 150}}]", "limits.cpu_percent"),
        ("[{name: a, url: http://nas:61208, password_env: 'no-dashes'}]", "password_env"),
        ("[{name: a, url: http://nas:61208, extra: 1}]", "extra"),
    ],
)
def test_invalid_hosts_are_rejected(tmp_path: Path, hosts: str, message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        load_config(write_config(tmp_path, f"hosts: {hosts}\n"))


def test_secrets_come_from_the_environment_or_dotenv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".env").write_text("FROM_FILE=file-secret\nEMPTY=\n", encoding="utf-8")
    monkeypatch.setenv("FROM_ENV", "env-secret")
    monkeypatch.setenv("FROM_FILE", "env-wins")

    assert read_secret("FROM_ENV") is not None
    assert read_secret("FROM_FILE").get_secret_value() == "env-wins"  # type: ignore[union-attr]
    monkeypatch.delenv("FROM_FILE")
    assert read_secret("FROM_FILE").get_secret_value() == "file-secret"  # type: ignore[union-attr]
    assert read_secret("EMPTY") is None
    assert read_secret("NOWHERE") is None

    config = AppConfig.model_validate(
        {
            "hosts": [
                {"name": "a", "url": GLANCES_URL, "password_env": "FROM_FILE"},
                {"name": "b", "url": GLANCES_URL, "password_env": "NOWHERE"},
            ]
        }
    )
    assert missing_secrets(config) == ["NOWHERE"]


# ------------------------------------------------------------------------------------ CLI


def test_validate_config_lists_hosts(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code = main(["-c", str(write_config(tmp_path)), "validate-config"])

    out = capsys.readouterr().out
    assert code == EXIT_OK
    assert "0 servicio(s), 1 equipo(s)" in out
    assert "zimablade" in out
    assert "90% / 90% / 80% / off" in out


def test_validate_config_reports_a_missing_password(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    text = HOSTS_YAML.replace("interval_seconds: 30", "password_env: ZIMA_GLANCES_PASSWORD")

    code = main(["-c", str(write_config(tmp_path, text)), "validate-config"])

    assert code == EXIT_CONFIG_ERROR
    assert "ZIMA_GLANCES_PASSWORD" in capsys.readouterr().out


def test_status_shows_hosts(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db = tmp_path / "uptime.db"
    repository = SQLiteRepository(db)
    repository.save_host_sample(make_host_sample(sampled_at=T0))
    repository.close()

    code = main(["-c", str(write_config(tmp_path)), "--db", str(db), "status"])

    out = capsys.readouterr().out
    assert code == EXIT_OK
    assert "uptime-monitor · equipos" in out
    assert "zimablade" in out
    assert "12%" in out  # CPU 12.5 %, rounded half to even
    assert "/ 20%" in out


# ------------------------------------------------------------------------------------ monitor


async def _eventually(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(2):
        while not condition():  # noqa: ASYNC110 - polling state that the monitor owns
            await asyncio.sleep(0.01)


async def test_monitor_samples_hosts_and_alerts(
    respx_mock: respx.MockRouter,
    client: httpx.AsyncClient,
    repository: SQLiteRepository,
    tmp_path: Path,
) -> None:
    path = write_config(
        tmp_path, HOSTS_YAML.replace("interval_seconds: 30", "failure_threshold: 1")
    )
    catalog = ServiceCatalog(load_config(path), path)
    notifier = RecordingNotifier()
    monitor = Monitor(
        catalog,
        HttpChecker(client, sleep=SleepRecorder()),
        repository,
        NotificationDispatcher([notifier]),
        glances=GlancesClient(client, clock=lambda: T0),
        clock=lambda: T0,
    )
    (host,) = catalog.config.hosts
    await monitor.restore_state()

    respx_mock.get(url__startswith=GLANCES_URL).mock(side_effect=httpx.ConnectError("refused"))
    await monitor.process_host(host)
    assert [alert.kind for alert in notifier.sent] == [AlertKind.HOST_DOWN]
    assert [record.key for record in repository.host_alerts("zimablade")] == ["unreachable"]

    respx_mock.reset()
    respx_mock.routes.clear()
    mock_glances(respx_mock)
    stop = asyncio.Event()
    task = asyncio.create_task(monitor.run(stop))
    await _eventually(lambda: monitor.host_state("zimablade").status is ServiceStatus.UP)
    assert monitor.running_hosts() == ["zimablade"]
    stop.set()
    await asyncio.wait_for(task, timeout=2)

    assert [alert.kind for alert in notifier.sent] == [
        AlertKind.HOST_DOWN,
        AlertKind.HOST_RECOVERED,
    ]
    assert repository.host_alerts("zimablade") == []
    last = repository.last_host_sample("zimablade")
    assert last is not None
    assert last.reachable
    assert last.cpu_percent == 12.5


async def test_open_alerts_survive_a_restart(
    client: httpx.AsyncClient, repository: SQLiteRepository, tmp_path: Path
) -> None:
    repository.open_host_alert(HostAlertRecord("zimablade", "disk:/mnt/data", T0, "Disco lleno"))
    config = load_config(write_config(tmp_path))
    monitor = Monitor(
        config,
        HttpChecker(client),
        repository,
        NotificationDispatcher([]),
        glances=GlancesClient(client),
    )

    await monitor.restore_state()

    assert monitor.host_state("zimablade").active == {"disk:/mnt/data": T0}


# ------------------------------------------------------------------------------------ outputs


@pytest.fixture
def seeded(repository: SQLiteRepository) -> SQLiteRepository:
    repository.save_host_sample(make_host_sample(sampled_at=T0))
    repository.open_host_alert(HostAlertRecord("zimablade", "cpu", T0, "CPU al 95 % (límite 90 %)"))
    return repository


def test_api_status_includes_hosts(seeded: SQLiteRepository, tmp_path: Path) -> None:
    config = load_config(write_config(tmp_path))
    with TestClient(create_app(config, seeded, clock=lambda: T0)) as api:
        body = api.get("/api/status").json()

    assert body["overall"] == "up"
    (host,) = body["hosts"]
    assert host["name"] == "zimablade"
    assert host["status"] == "up"
    assert (host["cpu_percent"], host["memory_percent"], host["temperature_c"]) == (12.5, 37.5, 52)
    assert host["disks"][0]["mount"] == "/"
    assert host["limits"] == {
        "cpu_percent": 90.0,
        "memory_percent": 90.0,
        "disk_percent": 80.0,
        "temperature_c": None,
    }
    assert host["alerts"] == [
        {"key": "cpu", "reason": "CPU al 95 % (límite 90 %)", "since": "2026-01-01T12:00:00Z"}
    ]
    assert len(host["cpu_history"]) == 48
    assert host["error"] is None


def test_a_host_that_does_not_respond_marks_the_overall_status(
    seeded: SQLiteRepository, tmp_path: Path
) -> None:
    seeded.save_host_sample(make_host_sample(reachable=False, sampled_at=T0, error="No responde"))
    seeded.open_host_alert(HostAlertRecord("zimablade", "unreachable", T0, "No responde"))
    config = load_config(write_config(tmp_path))
    with TestClient(create_app(config, seeded, clock=lambda: T0)) as api:
        body = api.get("/api/status").json()

    assert body["overall"] == "down"
    (host,) = body["hosts"]
    assert (host["status"], host["error"]) == ("down", "No responde")
    assert host["cpu_percent"] == 12.5  # the last values with data are still shown


def test_metrics_include_hosts(seeded: SQLiteRepository, tmp_path: Path) -> None:
    config = load_config(write_config(tmp_path))
    text = render_metrics([], build_host_summaries(seeded, config.hosts, T0))

    assert 'uptime_monitor_host_up{host="zimablade"} 1' in text
    assert 'uptime_monitor_host_cpu_ratio{host="zimablade"} 0.125' in text
    assert 'uptime_monitor_host_disk_used_ratio{host="zimablade",mount="/"} 0.2' in text
    assert 'uptime_monitor_host_temperature_celsius{host="zimablade"} 52' in text
    assert 'uptime_monitor_host_alerts_active{host="zimablade"} 1' in text
    assert "uptime_monitor_host" not in render_metrics([])


def test_phonebox_payload_includes_hosts(seeded: SQLiteRepository, tmp_path: Path) -> None:
    config = load_config(write_config(tmp_path))
    hosts = build_host_summaries(seeded, config.hosts, T0)

    payload = build_payload([], T0, interval_seconds=15, hosts=hosts)

    assert (payload["value"], payload["sub"], payload["total"]) == ("Todo operativo", "1/1 OK", 1)
    assert payload["schema"] == 2
    assert payload["hosts"] == [
        {
            "name": "zimablade",
            "status": "up",
            "down_since": None,
            "reason": None,
            "cause": None,
            "cpu": 12.5,
            "memory": 37.5,
            "disk": 20.0,
            "disk_mount": "/",
            "temperature": 52.0,
            "alerts": ["CPU al 95 % (límite 90 %)"],
            "issues": [
                {
                    "kind": "cpu",
                    "mount": None,
                    "value": 12.5,
                    "limit": 90,
                    "since": "2026-01-01T12:00:00+00:00",
                    "reason": "CPU al 95 % (límite 90 %)",
                }
            ],
        }
    ]

    seeded.open_host_alert(HostAlertRecord("zimablade", "unreachable", T0, "No responde"))
    down = build_payload(
        [], T0, interval_seconds=15, hosts=build_host_summaries(seeded, config.hosts, T0)
    )
    assert (down["value"], down["sub"], down["status"]) == ("1 caído", "zimablade", "down")
    host = down["hosts"][0]
    assert host["cpu"] is None  # stale values are not shown as current
    assert (host["reason"], host["down_since"]) == ("No responde", "2026-01-01T12:00:00+00:00")
    assert host["alerts"] == ["CPU al 95 % (límite 90 %)"]
    assert [issue["kind"] for issue in host["issues"]] == ["cpu"]  # the outage is not an issue


def test_phonebox_issues_describe_each_limit(seeded: SQLiteRepository, tmp_path: Path) -> None:
    for key in ("memory", "temperature", "disk:/", "disk:/gone"):
        seeded.open_host_alert(HostAlertRecord("zimablade", key, T0, None))
    config = load_config(write_config(tmp_path))

    def issues() -> dict[tuple[str, str | None], tuple[float | None, float | None]]:
        hosts = build_host_summaries(seeded, config.hosts, T0, detail=False)
        (host,) = build_payload([], T0, interval_seconds=15, hosts=hosts)["hosts"]
        assert host["alerts"] == ["CPU al 95 % (límite 90 %)"]  # only the alerts with text
        return {(i["kind"], i["mount"]): (i["value"], i["limit"]) for i in host["issues"]}

    assert issues() == {
        ("cpu", None): (12.5, 90),
        ("memory", None): (37.5, 90),
        ("temperature", None): (52.0, None),  # that limit is off in this config
        ("disk", "/"): (20.0, 80),
        ("disk", "/gone"): (None, 80),  # a disk that is no longer reported
    }
    seeded.close_host_alert("zimablade", "disk:/gone")
    seeded.open_host_alert(HostAlertRecord("zimablade", "future-kind", T0, None))
    assert issues()[("other", None)] == (None, None)


def test_light_host_summaries_skip_the_history(seeded: SQLiteRepository, tmp_path: Path) -> None:
    config = load_config(write_config(tmp_path))

    (light,) = build_host_summaries(seeded, config.hosts, T0, detail=False)
    (full,) = build_host_summaries(seeded, config.hosts, T0)

    assert (light.cpu_history, light.memory_history, light.availability_24h) == ((), (), None)
    assert len(full.cpu_history) == 48
    assert full.availability_24h == 100.0
    assert (light.status, light.last_reading, light.alerts) == (
        full.status,
        full.last_reading,
        full.alerts,
    )


def test_a_host_that_never_answered_has_no_status_yet(
    repository: SQLiteRepository, tmp_path: Path
) -> None:
    repository.save_host_sample(
        make_host_sample(reachable=False, sampled_at=T0, error="No responde")
    )
    config = load_config(write_config(tmp_path))
    with TestClient(create_app(config, repository, clock=lambda: T0)) as api:
        (host,) = api.get("/api/status").json()["hosts"]

    assert (host["status"], host["error"], host["sampled_at"]) == ("unknown", "No responde", None)
