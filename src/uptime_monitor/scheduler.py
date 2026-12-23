"""Asynchronous orchestrator.

* One loop per service (each with its own interval), one per host (resources read from
  Glances), an hourly retention job and, when configured, a loop that publishes the status to
  PhoneBox.
* Services added or removed from the dashboard start or stop their loop at once: the monitor
  follows the :class:`~uptime_monitor.catalog.ServiceCatalog`.
* The optional API runs in the same event loop.
* ``SIGINT``/``SIGTERM`` trigger a graceful shutdown: loops finish their current check (bounded
  by a grace period), the HTTP server drains, HTTP clients and the database are closed.
"""

import asyncio
import contextlib
import logging
import signal
import socket
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta
from types import FrameType
from typing import Any

from uptime_monitor.api.app import create_app
from uptime_monitor.api.server import EmbeddedServer, bind_socket, create_server
from uptime_monitor.catalog import ServiceCatalog
from uptime_monitor.config import AppConfig, Settings
from uptime_monitor.core.checker import HttpChecker
from uptime_monitor.core.evaluator import Evaluation, evaluate, restored_state
from uptime_monitor.core.glances import GlancesClient
from uptime_monitor.core.host_evaluator import HostEvaluation, evaluate_host, restored_host_state
from uptime_monitor.core.reporting import build_host_summaries, build_summaries
from uptime_monitor.domain.hosts import HostConfig, HostState
from uptime_monitor.domain.models import (
    AlertKind,
    ServiceConfig,
    ServiceState,
    ServiceStatus,
    utc_now,
)
from uptime_monitor.http_client import create_http_client
from uptime_monitor.integrations.phonebox import PhoneboxPublisher
from uptime_monitor.notifications.dispatcher import NotificationDispatcher, build_notifiers
from uptime_monitor.storage.repository import SQLiteRepository

logger = logging.getLogger(__name__)

MAINTENANCE_INTERVAL_SECONDS = 3_600.0
SHUTDOWN_GRACE_SECONDS = 10.0
_HOST_PROBLEMS = frozenset({AlertKind.HOST_DOWN, AlertKind.HOST_LIMIT})

SignalHandler = Callable[[int, FrameType | None], Any] | int


class Monitor:
    """Checks services, persists results, applies the evaluator and dispatches alerts."""

    def __init__(
        self,
        config: AppConfig | ServiceCatalog,
        checker: HttpChecker,
        repository: SQLiteRepository,
        dispatcher: NotificationDispatcher,
        *,
        clock: Callable[[], datetime] = utc_now,
        phonebox: PhoneboxPublisher | None = None,
        glances: GlancesClient | None = None,
    ) -> None:
        self._catalog = config if isinstance(config, ServiceCatalog) else ServiceCatalog(config)
        self._checker = checker
        self._repository = repository
        self._dispatcher = dispatcher
        self._clock = clock
        self._phonebox = phonebox
        self._glances = glances
        monitor = self._catalog.config.monitor
        self._ssl_cooldown = timedelta(hours=monitor.ssl_alert_cooldown_hours)
        self._retention = timedelta(days=monitor.retention_days)
        self._host_retention = timedelta(days=monitor.host_retention_days)
        self._states = {service.name: ServiceState() for service in self._services}
        self._host_states = {host.name: HostState() for host in self._hosts}
        # Running loops: name -> (the config it works with, its task).
        self._loops: dict[str, tuple[ServiceConfig, asyncio.Task[None]]] = {}
        self._host_loops: dict[str, tuple[HostConfig, asyncio.Task[None]]] = {}
        self._group: asyncio.TaskGroup | None = None
        self._stop: asyncio.Event | None = None

    @property
    def _services(self) -> tuple[ServiceConfig, ...]:
        return self._catalog.services

    @property
    def _hosts(self) -> tuple[HostConfig, ...]:
        return self._catalog.config.hosts

    def state(self, service_name: str) -> ServiceState:
        return self._states[service_name]

    def host_state(self, host_name: str) -> HostState:
        return self._host_states[host_name]

    def running_services(self) -> list[str]:
        """Names of the services whose check loop is running."""
        return sorted(name for name, (_, task) in self._loops.items() if not task.done())

    def running_hosts(self) -> list[str]:
        """Names of the hosts whose sampling loop is running."""
        return sorted(name for name, (_, task) in self._host_loops.items() if not task.done())

    async def restore_state(self) -> None:
        """Rebuild evaluator state from the database (open incidents, SSL alert cooldowns)."""
        open_incidents = await asyncio.to_thread(self._repository.open_incidents)
        ssl_alerts = await asyncio.to_thread(self._repository.ssl_alerts)
        incident_start = {incident.service_name: incident.started_at for incident in open_incidents}
        for service in self._services:
            self._states[service.name] = restored_state(
                incident_start.get(service.name), ssl_alerts.get(service.name)
            )
        for host in self._hosts:
            await self._restore_host_state(host.name)
        down = sorted(name for name, st in self._states.items() if st.status is ServiceStatus.DOWN)
        logger.info("State restored", extra={"down_services": ",".join(down) or "-"})

    async def _restore_host_state(self, name: str) -> None:
        records = await asyncio.to_thread(self._repository.host_alerts, name)
        self._host_states[name] = restored_host_state(records)

    async def process(self, service: ServiceConfig) -> Evaluation:
        """Run one full cycle for ``service``: check -> persist -> evaluate -> notify."""
        result = await self._checker.check(service)
        await asyncio.to_thread(self._repository.save_check, result)
        logger.debug(
            "Check completed",
            extra={
                "service": service.name,
                "success": result.success,
                "status_code": result.status_code,
                "latency_ms": result.latency_ms,
                "attempts": result.attempts,
            },
        )
        evaluation = evaluate(
            service,
            self._states.get(service.name, ServiceState()),
            result,
            ssl_alert_cooldown=self._ssl_cooldown,
        )
        self._states[service.name] = evaluation.state
        await self._persist(service, evaluation)
        for alert in evaluation.alerts:
            await self._dispatcher.dispatch(alert)
        return evaluation

    async def _persist(self, service: ServiceConfig, evaluation: Evaluation) -> None:
        transition = evaluation.transition
        if transition is not None and transition.current is ServiceStatus.DOWN:
            await asyncio.to_thread(
                self._repository.open_incident,
                service.name,
                transition.incident_started_at or transition.occurred_at,
                transition.reason,
            )
            logger.warning(
                "Service is DOWN", extra={"service": service.name, "reason": transition.reason}
            )
        elif transition is not None and transition.previous is ServiceStatus.DOWN:
            await asyncio.to_thread(
                self._repository.close_incident, service.name, transition.occurred_at
            )
            downtime = transition.incident_duration or timedelta()
            logger.info(
                "Service recovered",
                extra={"service": service.name, "downtime_s": downtime.total_seconds()},
            )
        elif transition is not None:
            logger.info("Service is UP", extra={"service": service.name})

        ssl_alerted_at = evaluation.state.last_ssl_alert_at
        if ssl_alerted_at is not None and any(
            alert.kind is AlertKind.SSL_EXPIRING for alert in evaluation.alerts
        ):
            await asyncio.to_thread(self._repository.record_ssl_alert, service.name, ssl_alerted_at)

    async def process_host(self, host: HostConfig) -> HostEvaluation:
        """Run one full cycle for ``host``: sample -> persist -> evaluate -> notify."""
        if self._glances is None:
            raise RuntimeError("no Glances client configured")
        sample = await self._glances.sample(host)
        await asyncio.to_thread(self._repository.save_host_sample, sample)
        evaluation = evaluate_host(host, self._host_states.get(host.name, HostState()), sample)
        self._host_states[host.name] = evaluation.state
        for record in evaluation.opened:
            await asyncio.to_thread(self._repository.open_host_alert, record)
        for key in evaluation.closed:
            await asyncio.to_thread(self._repository.close_host_alert, host.name, key)
        for alert in evaluation.alerts:
            level = logging.WARNING if alert.kind in _HOST_PROBLEMS else logging.INFO
            logger.log(
                level,
                "Host alert",
                extra={"host": host.name, "alert": alert.kind, "reason": alert.reason},
            )
            await self._dispatcher.dispatch(alert)
        if not sample.reachable:
            logger.debug("Host sample failed", extra={"host": host.name, "error": sample.error})
        return evaluation

    async def purge_old_data(self) -> int:
        now = self._clock()
        deleted = await asyncio.to_thread(
            self._repository.purge_before,
            now - self._retention,
            [service.name for service in self._services],
        )
        deleted += await asyncio.to_thread(
            self._repository.purge_host_data,
            now - self._host_retention,
            [host.name for host in self._hosts],
        )
        if deleted:
            logger.info("Old records purged", extra={"deleted": deleted})
        return deleted

    async def publish_status(self, publisher: PhoneboxPublisher) -> bool:
        """Send the current summary of every service and host to PhoneBox.

        Runs every few seconds, so it reads only what the push carries (``detail=False``).
        """
        now = self._clock()
        summaries = await asyncio.to_thread(
            build_summaries, self._repository, self._services, now, detail=False
        )
        hosts = await asyncio.to_thread(
            build_host_summaries, self._repository, self._hosts, now, detail=False
        )
        return await publisher.publish(summaries, now, hosts=hosts)

    async def run(self, stop: asyncio.Event) -> None:
        """Run every service and host loop and the background jobs until ``stop`` is set."""
        loop = asyncio.get_running_loop()

        def on_catalog_change() -> None:  # may be called from an API worker thread
            with contextlib.suppress(RuntimeError):  # the loop is already closed
                loop.call_soon_threadsafe(self._sync_loops)

        async with asyncio.TaskGroup() as group:
            self._group, self._stop = group, stop
            unsubscribe = self._catalog.subscribe(on_catalog_change)
            try:
                self._sync_loops()
                group.create_task(self._maintenance_loop(stop), name="maintenance")
                if self._phonebox is not None:
                    group.create_task(self._phonebox_loop(self._phonebox, stop), name="phonebox")
                await stop.wait()  # keeps the group open so that new services can join it
            finally:
                unsubscribe()
                self._group = None

    def _sync_loops(self) -> None:
        self._sync_service_loops()
        self._sync_host_loops()

    def _sync_host_loops(self) -> None:
        """Same as :meth:`_sync_service_loops`, for the hosts of ``config.yaml``."""
        group, stop = self._group, self._stop
        if group is None or stop is None or stop.is_set() or self._glances is None:
            return
        wanted = {host.name: host for host in self._hosts}
        for name, (host, task) in list(self._host_loops.items()):
            if wanted.get(name) != host:
                task.cancel()
                del self._host_loops[name]
                if name not in wanted:
                    self._host_states.pop(name, None)
                    logger.info("Host loop stopped", extra={"host": name})
        for name, host in wanted.items():
            if name not in self._host_loops:
                restore = name not in self._host_states
                task = group.create_task(
                    self._host_loop(host, stop, restore=restore), name=f"host:{name}"
                )
                self._host_loops[name] = (host, task)

    def _sync_service_loops(self) -> None:
        """Start a loop for each new or changed service and cancel those of removed ones."""
        group, stop = self._group, self._stop
        if group is None or stop is None or stop.is_set():
            return
        wanted = {service.name: service for service in self._services}
        for name, (service, task) in list(self._loops.items()):
            if wanted.get(name) != service:
                task.cancel()
                del self._loops[name]
                if name not in wanted:
                    self._states.pop(name, None)
                    logger.info("Service loop stopped", extra={"service": name})
        for name, service in wanted.items():
            if name not in self._loops:
                restore = name not in self._states  # added while running
                task = group.create_task(
                    self._service_loop(service, stop, restore=restore), name=f"check:{name}"
                )
                self._loops[name] = (service, task)

    async def _restore_service_state(self, name: str) -> None:
        open_incidents = await asyncio.to_thread(self._repository.open_incidents)
        ssl_alerts = await asyncio.to_thread(self._repository.ssl_alerts)
        started = next((i.started_at for i in open_incidents if i.service_name == name), None)
        self._states[name] = restored_state(started, ssl_alerts.get(name))

    async def _service_loop(
        self, service: ServiceConfig, stop: asyncio.Event, *, restore: bool = False
    ) -> None:
        loop = asyncio.get_running_loop()
        if restore:
            try:
                await self._restore_service_state(service.name)
            except Exception:
                logger.exception("State restore failed", extra={"service": service.name})
                self._states[service.name] = ServiceState()
            logger.info("Service loop started", extra={"service": service.name})
        while not stop.is_set():
            started = loop.time()
            try:
                await self.process(service)
            except Exception:
                logger.exception("Check cycle failed", extra={"service": service.name})
            await _wait_for_stop(stop, service.interval_seconds - (loop.time() - started))

    async def _host_loop(self, host: HostConfig, stop: asyncio.Event, *, restore: bool) -> None:
        loop = asyncio.get_running_loop()
        if restore:
            try:
                await self._restore_host_state(host.name)
            except Exception:
                logger.exception("State restore failed", extra={"host": host.name})
                self._host_states[host.name] = HostState()
        logger.info("Host loop started", extra={"host": host.name})
        while not stop.is_set():
            started = loop.time()
            try:
                await self.process_host(host)
            except Exception:
                logger.exception("Host cycle failed", extra={"host": host.name})
            await _wait_for_stop(stop, host.interval_seconds - (loop.time() - started))

    async def _maintenance_loop(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await self.purge_old_data()
            except Exception:
                logger.exception("Retention cleanup failed")
            await _wait_for_stop(stop, MAINTENANCE_INTERVAL_SECONDS)

    async def _phonebox_loop(self, publisher: PhoneboxPublisher, stop: asyncio.Event) -> None:
        loop = asyncio.get_running_loop()
        while not stop.is_set():
            started = loop.time()
            try:
                await self.publish_status(publisher)
            except Exception:
                logger.exception("PhoneBox publish cycle failed")
            await _wait_for_stop(stop, publisher.interval_seconds - (loop.time() - started))


async def _wait_for_stop(stop: asyncio.Event, seconds: float) -> None:
    """Sleep ``seconds`` or until ``stop`` is set, whichever comes first."""
    if seconds <= 0:
        return
    with contextlib.suppress(TimeoutError):
        async with asyncio.timeout(seconds):
            await stop.wait()


@contextlib.contextmanager
def shutdown_signals(stop: asyncio.Event) -> Iterator[None]:
    """Set ``stop`` on SIGINT/SIGTERM. Works on POSIX loops and on Windows."""
    loop = asyncio.get_running_loop()

    def request_stop(signal_name: str) -> None:
        if not stop.is_set():
            logger.info("Shutdown requested", extra={"signal": signal_name})
            stop.set()

    def fallback_handler(signum: int, _frame: FrameType | None) -> None:
        loop.call_soon_threadsafe(request_stop, signal.Signals(signum).name)

    via_loop: list[signal.Signals] = []
    previous: dict[signal.Signals, SignalHandler] = {}
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, request_stop, sig.name)
            via_loop.append(sig)
        except NotImplementedError:  # Windows event loops have no add_signal_handler
            handler = signal.signal(sig, fallback_handler)
            if handler is not None:
                previous[sig] = handler
    try:
        yield
    finally:
        for sig in via_loop:
            loop.remove_signal_handler(sig)
        for sig, handler in previous.items():
            signal.signal(sig, handler)


async def _supervise(
    monitor: Monitor,
    stop: asyncio.Event,
    server: EmbeddedServer | None,
    sock: socket.socket | None,
) -> bool:
    """Run the components until ``stop`` is set; ``False`` if one of them died on its own."""
    components = [asyncio.create_task(monitor.run(stop), name="monitor")]
    if server is not None and sock is not None:
        components.append(asyncio.create_task(server.serve(sockets=[sock]), name="api"))
    stop_waiter = asyncio.create_task(stop.wait(), name="stop-waiter")

    done, _ = await asyncio.wait({stop_waiter, *components}, return_when=asyncio.FIRST_COMPLETED)
    healthy = stop_waiter in done
    if not healthy:
        for task in done:
            error = None if task.cancelled() else task.exception()
            logger.error(
                "Component stopped unexpectedly",
                exc_info=error,
                extra={"component": task.get_name()},
            )
        stop.set()
    await stop_waiter

    if server is not None:
        server.should_exit = True
    _, pending = await asyncio.wait(components, timeout=SHUTDOWN_GRACE_SECONDS)
    for task in pending:
        logger.warning(
            "Cancelling component after grace period", extra={"component": task.get_name()}
        )
        task.cancel()
    await asyncio.gather(*pending, return_exceptions=True)
    return healthy


async def run_monitor(settings: Settings, config: AppConfig, *, with_api: bool) -> bool:
    """Run the monitor (and the API) until a shutdown signal. ``False`` on abnormal exit.

    Raises :class:`OSError` if the API address cannot be bound.
    """
    sock = bind_socket(settings.api_host, settings.api_port) if with_api else None
    repository = SQLiteRepository(settings.db_path)
    try:
        async with (
            create_http_client(
                config.monitor.user_agent,
                max_connections=config.monitor.concurrency,
                keepalive=False,
            ) as check_client,
            create_http_client(config.monitor.user_agent) as notify_client,
            create_http_client(config.monitor.user_agent, max_connections=10) as glances_client,
        ):
            dispatcher = NotificationDispatcher(build_notifiers(settings, notify_client))
            checker = HttpChecker(check_client, concurrency=config.monitor.concurrency)
            push_url = settings.phonebox_push_url
            phonebox = (
                None
                if push_url is None
                else PhoneboxPublisher(
                    notify_client, push_url, interval_seconds=settings.phonebox_interval_seconds
                )
            )
            catalog = ServiceCatalog(
                config, None if settings.api_read_only else settings.config_path
            )
            monitor = Monitor(
                catalog,
                checker,
                repository,
                dispatcher,
                phonebox=phonebox,
                glances=GlancesClient(glances_client),
            )
            await monitor.restore_state()
            server = create_server(create_app(catalog, repository)) if sock is not None else None
            logger.info(
                "Monitor started",
                extra={
                    "services": len(catalog.services),
                    "hosts": len(catalog.config.hosts),
                    "editable": catalog.editable,
                    "channels": ",".join(dispatcher.channels) or "none",
                    "api": f"http://{settings.api_host}:{settings.api_port}" if sock else "off",
                    "phonebox": f"key={settings.phonebox_key}" if phonebox else "off",
                },
            )
            stop = asyncio.Event()
            with shutdown_signals(stop):
                return await _supervise(monitor, stop, server, sock)
    finally:
        repository.close()
        if sock is not None:
            sock.close()
        logger.info("Shutdown complete")
