"""Monitor orchestration: check -> persist -> evaluate -> notify, restore and shutdown."""

import asyncio
import logging
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
import respx

from tests.factories import T0, URL, RecordingNotifier, SleepRecorder, make_result
from uptime_monitor.catalog import ServiceCatalog
from uptime_monitor.config import AppConfig, load_config
from uptime_monitor.core.checker import HttpChecker
from uptime_monitor.domain.models import AlertKind, ServiceStatus
from uptime_monitor.notifications.dispatcher import NotificationDispatcher
from uptime_monitor.scheduler import Monitor
from uptime_monitor.storage.repository import SQLiteRepository


def make_config(**service: object) -> AppConfig:
    return AppConfig.model_validate(
        {
            "monitor": {"retention_days": 30},
            "services": [{"name": "api", "url": URL, "retries": 0} | service],
        }
    )


@pytest.fixture
def notifier() -> RecordingNotifier:
    return RecordingNotifier()


def make_monitor(
    config: AppConfig | ServiceCatalog,
    client: httpx.AsyncClient,
    repository: SQLiteRepository,
    notifier: RecordingNotifier,
) -> Monitor:
    checker = HttpChecker(client, sleep=SleepRecorder())
    return Monitor(
        config, checker, repository, NotificationDispatcher([notifier]), clock=lambda: T0
    )


async def test_down_then_recovered_cycle(
    respx_mock: respx.MockRouter,
    client: httpx.AsyncClient,
    repository: SQLiteRepository,
    notifier: RecordingNotifier,
) -> None:
    respx_mock.get(URL).mock(
        side_effect=[
            httpx.Response(200),
            httpx.Response(503),
            httpx.Response(503),
            httpx.Response(200),
        ]
    )
    config = make_config()
    monitor = make_monitor(config, client, repository, notifier)
    service = config.services[0]
    await monitor.restore_state()

    await monitor.process(service)  # UNKNOWN -> UP, silent
    assert monitor.state("api").status is ServiceStatus.UP
    assert notifier.sent == []

    await monitor.process(service)  # UP -> DOWN: incident opened + alert
    assert monitor.state("api").status is ServiceStatus.DOWN
    (incident,) = repository.open_incidents()
    assert incident.reason == "HTTP 503 inesperado (esperado: 200)"

    await monitor.process(service)  # still DOWN: no spam
    assert [alert.kind for alert in notifier.sent] == [AlertKind.DOWN]

    await monitor.process(service)  # DOWN -> UP: incident closed + alert
    assert [alert.kind for alert in notifier.sent] == [AlertKind.DOWN, AlertKind.RECOVERED]
    assert repository.open_incidents() == []
    (closed,) = repository.recent_incidents()
    assert closed.ended_at is not None
    assert repository.uptime_percent("api", T0 - timedelta(days=3650)) == 50.0


async def test_restart_resumes_open_incident_without_new_down_alert(
    respx_mock: respx.MockRouter,
    client: httpx.AsyncClient,
    repository: SQLiteRepository,
    notifier: RecordingNotifier,
) -> None:
    repository.open_incident("api", T0, "HTTP 503")
    respx_mock.get(URL).mock(side_effect=[httpx.Response(503), httpx.Response(200)])
    config = make_config()
    monitor = make_monitor(config, client, repository, notifier)

    await monitor.restore_state()
    assert monitor.state("api").status is ServiceStatus.DOWN

    await monitor.process(config.services[0])
    assert notifier.sent == []
    evaluation = await monitor.process(config.services[0])

    assert [alert.kind for alert in notifier.sent] == [AlertKind.RECOVERED]
    assert evaluation.transition is not None
    assert evaluation.transition.incident_started_at == T0


async def test_restore_state_loads_ssl_alert_cooldown(
    client: httpx.AsyncClient, repository: SQLiteRepository, notifier: RecordingNotifier
) -> None:
    repository.record_ssl_alert("api", T0)
    monitor = make_monitor(make_config(), client, repository, notifier)

    await monitor.restore_state()

    assert monitor.state("api").last_ssl_alert_at == T0


async def test_purge_old_data_uses_retention(
    client: httpx.AsyncClient, repository: SQLiteRepository, notifier: RecordingNotifier
) -> None:
    repository.save_check(make_result(at=T0 - timedelta(days=31)))
    repository.save_check(make_result(at=T0 - timedelta(days=1)))
    monitor = make_monitor(make_config(), client, repository, notifier)

    assert await monitor.purge_old_data() == 1


async def test_run_checks_until_stopped(
    respx_mock: respx.MockRouter,
    client: httpx.AsyncClient,
    repository: SQLiteRepository,
    notifier: RecordingNotifier,
) -> None:
    checked = asyncio.Event()

    def respond(_request: httpx.Request) -> httpx.Response:
        checked.set()
        return httpx.Response(200)

    route = respx_mock.get(URL).mock(side_effect=respond)
    monitor = make_monitor(make_config(interval_seconds=60), client, repository, notifier)
    stop = asyncio.Event()

    task = asyncio.create_task(monitor.run(stop))
    await asyncio.wait_for(checked.wait(), timeout=2)
    stop.set()

    # The loop then sleeps its 60 s interval: stopping must interrupt it immediately.
    await asyncio.wait_for(task, timeout=2)
    assert route.call_count == 1
    assert repository.last_check("api") is not None


class _LogEvent(logging.Handler):
    """Sets an asyncio event when a given message is logged."""

    def __init__(self, message: str) -> None:
        super().__init__()
        self.message = message
        self.seen = asyncio.Event()

    def emit(self, record: logging.LogRecord) -> None:
        if record.getMessage() == self.message:
            self.seen.set()


async def test_errors_in_a_cycle_do_not_kill_the_loop(
    respx_mock: respx.MockRouter, client: httpx.AsyncClient, notifier: RecordingNotifier
) -> None:
    respx_mock.get(URL).respond(200)
    broken = SQLiteRepository(":memory:")
    broken.close()  # every write now raises sqlite3.ProgrammingError
    monitor = make_monitor(make_config(interval_seconds=5), client, broken, notifier)
    failure_logged = _LogEvent("Check cycle failed")
    scheduler_logger = logging.getLogger("uptime_monitor.scheduler")
    scheduler_logger.addHandler(failure_logged)
    stop = asyncio.Event()

    try:
        task = asyncio.create_task(monitor.run(stop))
        await asyncio.wait_for(failure_logged.seen.wait(), timeout=2)
        stop.set()
        await asyncio.wait_for(task, timeout=2)  # the loop survived and still stops cleanly
    finally:
        scheduler_logger.removeHandler(failure_logged)


async def _eventually(condition: Callable[[], bool]) -> None:
    """Wait (at most 2 s) until ``condition`` holds: the monitor reacts on its own schedule."""
    async with asyncio.timeout(2):
        while not condition():  # noqa: ASYNC110 - polling state that the monitor owns
            await asyncio.sleep(0.01)


async def test_services_added_and_removed_while_running(
    respx_mock: respx.MockRouter,
    client: httpx.AsyncClient,
    repository: SQLiteRepository,
    notifier: RecordingNotifier,
    tmp_path: Path,
) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(f"services:\n  - name: api\n    url: {URL}\n    retries: 0\n", encoding="utf-8")
    catalog = ServiceCatalog(load_config(path), path)
    respx_mock.get(URL).mock(return_value=httpx.Response(200))
    new_route = respx_mock.get("https://new.example.com/").mock(return_value=httpx.Response(200))
    monitor = make_monitor(catalog, client, repository, notifier)
    await monitor.restore_state()
    stop = asyncio.Event()
    task = asyncio.create_task(monitor.run(stop))
    await _eventually(lambda: monitor.running_services() == ["api"])

    def new_is_up() -> bool:
        try:
            return monitor.state("new").status is ServiceStatus.UP
        except KeyError:
            return False

    # The API changes the catalog from a worker thread, not from the event loop.
    await asyncio.to_thread(catalog.add, "https://new.example.com", "new")
    await _eventually(new_is_up)
    assert monitor.running_services() == ["api", "new"]
    assert new_route.call_count == 1

    await asyncio.to_thread(catalog.remove, "api")
    await _eventually(lambda: monitor.running_services() == ["new"])
    with pytest.raises(KeyError):
        monitor.state("api")

    stop.set()
    await asyncio.wait_for(task, timeout=2)
