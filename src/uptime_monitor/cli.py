"""Command line interface: ``run``, ``status``, ``check-once`` and ``validate-config``.

Exit codes: 0 OK · 1 failure (a check failed, the service could not start) · 2 invalid
configuration · 130 interrupted.
"""

import argparse
import asyncio
import io
import sys
from collections.abc import Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.markup import escape
from rich.table import Table

from uptime_monitor import __version__
from uptime_monitor.config import (
    AppConfig,
    ConfigError,
    Settings,
    load_config,
    load_settings,
    missing_secrets,
)
from uptime_monitor.core.checker import HttpChecker
from uptime_monitor.core.reporting import build_host_summaries, build_summaries
from uptime_monitor.domain.hosts import HostConfig, HostSummary
from uptime_monitor.domain.models import (
    CheckResult,
    ServiceConfig,
    ServiceStatus,
    ServiceSummary,
    utc_now,
)
from uptime_monitor.http_client import create_http_client
from uptime_monitor.logging_setup import configure_logging
from uptime_monitor.scheduler import run_monitor
from uptime_monitor.storage.repository import SQLiteRepository

EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_CONFIG_ERROR = 2
EXIT_INTERRUPTED = 130

_STATUS_LABEL = {
    ServiceStatus.UP: "[bold green]● UP[/]",
    ServiceStatus.DOWN: "[bold red]● DOWN[/]",
    ServiceStatus.UNKNOWN: "[dim]● SIN DATOS[/]",
}
_EMPTY = "[dim]—[/]"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="uptime-monitor",
        description="Monitor de disponibilidad (uptime) con alertas, API REST y dashboard.",
    )
    parser.add_argument("-V", "--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "-c",
        "--config",
        type=Path,
        help="ruta a config.yaml (por defecto: $UPTIME_CONFIG_PATH o ./config.yaml)",
    )
    parser.add_argument(
        "--db",
        type=Path,
        help="ruta a la base de datos SQLite (por defecto: $UPTIME_DB_PATH o ./data/uptime.db)",
    )
    commands = parser.add_subparsers(dest="command", required=True, metavar="<comando>")

    run = commands.add_parser("run", help="inicia el monitor (y, opcionalmente, la API/dashboard)")
    run.add_argument("--no-api", action="store_true", help="no arrancar la API ni el dashboard")
    run.add_argument("--host", help="host de la API (por defecto: $UPTIME_API_HOST o 127.0.0.1)")
    run.add_argument(
        "--port", type=int, help="puerto de la API (por defecto: $UPTIME_API_PORT o 8080)"
    )

    commands.add_parser("status", help="tabla con estado, latencia y uptime de cada servicio")

    once = commands.add_parser(
        "check-once", help="ejecuta una ronda de checks y sale con código 1 si alguno falla"
    )
    once.add_argument(
        "-s",
        "--service",
        action="append",
        metavar="NOMBRE",
        help="limita la ronda a este servicio (se puede repetir)",
    )

    commands.add_parser("validate-config", help="valida config.yaml y .env antes de desplegar")
    return parser


def _tolerate_legacy_encodings() -> None:
    """Print ``?`` instead of crashing when the output encoding lacks a symbol.

    On Windows, output redirected to a file or a pipe uses the ANSI code page (cp1252),
    which has no ``✓``, ``✗`` or ``●``.
    """
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(errors="replace")


def main(argv: Sequence[str] | None = None) -> int:
    _tolerate_legacy_encodings()
    parser = build_parser()
    args = parser.parse_args(argv)
    console = Console()
    errors = Console(stderr=True)

    overrides: dict[str, Any] = {
        "config_path": args.config,
        "db_path": args.db,
        "api_host": getattr(args, "host", None),
        "api_port": getattr(args, "port", None),
    }
    try:
        settings = load_settings(
            **{key: value for key, value in overrides.items() if value is not None}
        )
        config = load_config(settings.config_path)
    except ConfigError as exc:
        errors.print("[bold red]✗ Configuración inválida[/]")
        errors.print(escape(str(exc)))
        return EXIT_CONFIG_ERROR

    configure_logging(settings.log_level, settings.log_format)
    # argparse guarantees ``command`` is one of the four sub-commands.
    if args.command == "run":
        return _run(settings, config, with_api=not args.no_api, errors=errors)
    if args.command == "status":
        return _status(settings, config, console)
    if args.command == "check-once":
        return _check_once(config, args.service, console, errors)
    return _validate_config(settings, config, console)


# ---------------------------------------------------------------------------- commands


def _run(settings: Settings, config: AppConfig, *, with_api: bool, errors: Console) -> int:
    try:
        healthy = asyncio.run(run_monitor(settings, config, with_api=with_api))
    except OSError as exc:
        errors.print(f"[bold red]✗ No se pudo iniciar el monitor:[/] {escape(str(exc))}")
        return EXIT_FAILURE
    except KeyboardInterrupt:
        return EXIT_INTERRUPTED
    return EXIT_OK if healthy else EXIT_FAILURE


_NO_SERVICES = (
    "[yellow]Aún no hay webs que vigilar.[/] Añádelas con el botón [bold]+[/] del dashboard "
    "o en la lista [bold]services[/] de config.yaml."
)


def _status(settings: Settings, config: AppConfig, console: Console) -> int:
    if not config.services and not config.hosts:
        console.print(_NO_SERVICES)
        return EXIT_OK
    if not settings.db_path.exists():
        console.print(
            f"[yellow]Aún no hay datos:[/] {escape(str(settings.db_path))} no existe. "
            "Arranca el monitor con [bold]uptime-monitor run[/]."
        )
        return EXIT_OK
    repository = SQLiteRepository(settings.db_path)
    try:
        now = utc_now()
        summaries = build_summaries(repository, config.services, now)
        hosts = build_host_summaries(repository, config.hosts, now)
    finally:
        repository.close()
    console.print(_status_table(summaries, now) if summaries else _NO_SERVICES)
    if hosts:
        console.print(_hosts_table(hosts, now))
    return EXIT_OK


def _check_once(
    config: AppConfig, names: list[str] | None, console: Console, errors: Console
) -> int:
    services = config.services
    if names:
        unknown = sorted(set(names) - {service.name for service in services})
        if unknown:
            errors.print(f"[bold red]✗ Servicio(s) desconocido(s):[/] {escape(', '.join(unknown))}")
            return EXIT_CONFIG_ERROR
        services = tuple(service for service in services if service.name in names)
    if not services:
        console.print(_NO_SERVICES)
        return EXIT_OK

    try:
        results = asyncio.run(_run_checks(config, services))
    except KeyboardInterrupt:
        return EXIT_INTERRUPTED
    console.print(_results_table(results))
    failed = sum(not result.success for result in results)
    if failed:
        console.print(f"[bold red]✗ {failed} de {len(results)} servicio(s) con fallos[/]")
        return EXIT_FAILURE
    console.print(f"[bold green]✓ {len(results)} servicio(s) OK[/]")
    return EXIT_OK


async def _run_checks(config: AppConfig, services: Sequence[ServiceConfig]) -> list[CheckResult]:
    async with create_http_client(
        config.monitor.user_agent, max_connections=config.monitor.concurrency, keepalive=False
    ) as client:
        checker = HttpChecker(client, concurrency=config.monitor.concurrency)
        return await checker.check_many(services)


def _validate_config(settings: Settings, config: AppConfig, console: Console) -> int:
    console.print(
        f"[bold green]✓ Configuración válida[/] ({escape(str(settings.config_path))}): "
        f"{len(config.services)} servicio(s)"
        + (f", {len(config.hosts)} equipo(s)" if config.hosts else "")
    )
    table = Table(header_style="bold")
    for column in (
        "Servicio",
        "URL",
        "Intervalo",
        "Timeout",
        "Reintentos",
        "Umbral ↓/↑",
        "HTTP OK",
    ):
        table.add_column(column)
    table.add_column("Keyword")
    for service in config.services:
        table.add_row(
            escape(service.name),
            escape(f"{service.method} {service.url}"),
            f"{service.interval_seconds:g}s",
            f"{service.timeout_seconds:g}s",
            str(service.retries),
            f"{service.failure_threshold}/{service.recovery_threshold}",
            ", ".join(str(code) for code in service.expected_status),
            escape(service.keyword) if service.keyword else _EMPTY,
        )
    console.print(table if config.services else _NO_SERVICES)
    if config.hosts:
        console.print(_host_config_table(config.hosts))
    channels = settings.enabled_channels
    console.print(
        "Notificaciones: "
        + (", ".join(channels) if channels else "[yellow]ninguna (configúralas en .env)[/]")
    )
    console.print(
        f"Base de datos: {escape(str(settings.db_path))} · "
        f"API: http://{escape(settings.api_host)}:{settings.api_port}"
    )
    missing = missing_secrets(config)
    if missing:
        console.print(
            f"[bold red]✗ Falta en el entorno o en .env:[/] {escape(', '.join(missing))} "
            "(password_env de los equipos)"
        )
        return EXIT_CONFIG_ERROR
    return EXIT_OK


# ---------------------------------------------------------------------------- rendering


def _ms(value: float | None) -> str:
    return _EMPTY if value is None else f"{value:.0f} ms"


def _pct(value: float | None) -> str:
    if value is None:
        return _EMPTY
    color = "green" if value >= 99.9 else "yellow" if value >= 95 else "red"
    return f"[{color}]{value:.2f}%[/]"


def _ssl_days(expires_at: datetime | None, now: datetime) -> str:
    if expires_at is None:
        return _EMPTY
    days = (expires_at - now) // timedelta(days=1)
    return f"[yellow]{days} d[/]" if days < 14 else f"{days} d"


def _ago(moment: datetime, now: datetime) -> str:
    seconds = int((now - moment).total_seconds())
    if seconds < 60:
        return f"hace {seconds}s"
    if seconds < 3600:
        return f"hace {seconds // 60}m"
    return f"hace {seconds // 3600}h"


def _status_table(summaries: Sequence[ServiceSummary], now: datetime) -> Table:
    table = Table(title="uptime-monitor · estado", header_style="bold")
    table.add_column("Servicio")
    table.add_column("Estado")
    for column in ("Latencia", "Media 24h", "p95 24h", "Uptime 24h", "7d", "30d", "SSL"):
        table.add_column(column, justify="right")
    table.add_column("Último check")
    for summary in summaries:
        last = summary.last_check
        table.add_row(
            escape(summary.name),
            _STATUS_LABEL[summary.status],
            _ms(None if last is None else last.latency_ms),
            _ms(summary.latency_24h.avg_ms),
            _ms(summary.latency_24h.p95_ms),
            _pct(summary.uptime_24h),
            _pct(summary.uptime_7d),
            _pct(summary.uptime_30d),
            _ssl_days(summary.ssl_expires_at, now),
            _EMPTY if last is None else _ago(last.checked_at, now),
        )
    return table


def _limit(value: float | None, unit: str = "%") -> str:
    return "off" if value is None else f"{value:g}{unit}"


def _host_config_table(hosts: Sequence[HostConfig]) -> Table:
    table = Table(header_style="bold")
    for column in ("Equipo", "Glances", "Intervalo", "Límites CPU/RAM/Disco/Temp", "Contraseña"):
        table.add_column(column)
    for host in hosts:
        limits = host.limits
        table.add_row(
            escape(host.name),
            escape(str(host.url)),
            f"{host.interval_seconds:g}s",
            " / ".join(
                (
                    _limit(limits.cpu_percent),
                    _limit(limits.memory_percent),
                    _limit(limits.disk_percent),
                    _limit(limits.temperature_c, " °C"),
                )
            ),
            escape(host.password_env) if host.password_env else _EMPTY,
        )
    return table


def _usage(value: float | None, limit: float | None, unit: str = "%") -> str:
    if value is None:
        return _EMPTY
    text = f"{value:.0f}{unit}"
    if limit is not None and value >= limit:
        return f"[bold red]{text}[/]"
    return f"[yellow]{text}[/]" if limit is not None and value >= limit - 10 else text


def _hosts_table(hosts: Sequence[HostSummary], now: datetime) -> Table:
    table = Table(title="uptime-monitor · equipos", header_style="bold")
    table.add_column("Equipo")
    table.add_column("Estado")
    for column in ("CPU", "RAM", "Temp.", "Disco más lleno"):
        table.add_column(column, justify="right")
    table.add_column("Último dato")
    for summary in hosts:
        reading = summary.last_reading
        limits = summary.limits
        fullest = max(reading.disks, key=lambda d: d.percent, default=None) if reading else None
        disk = (
            _EMPTY
            if fullest is None
            else f"{escape(fullest.mount)} {_usage(fullest.percent, limits.disk_percent)}"
        )
        table.add_row(
            escape(summary.name),
            _STATUS_LABEL[summary.status],
            _usage(reading.cpu_percent if reading else None, limits.cpu_percent),
            _usage(reading.memory_percent if reading else None, limits.memory_percent),
            _usage(reading.temperature_c if reading else None, limits.temperature_c, " °C"),
            disk,
            _EMPTY if reading is None else _ago(reading.sampled_at, now),
        )
    return table


def _results_table(results: Sequence[CheckResult]) -> Table:
    table = Table(title="uptime-monitor · check-once", header_style="bold")
    table.add_column("Servicio")
    table.add_column("Resultado")
    table.add_column("HTTP", justify="right")
    table.add_column("Latencia", justify="right")
    table.add_column("Intentos", justify="right")
    table.add_column("SSL", justify="right")
    table.add_column("Detalle")
    for result in results:
        table.add_row(
            escape(result.service_name),
            "[bold green]✓ OK[/]" if result.success else "[bold red]✗ FALLO[/]",
            _EMPTY if result.status_code is None else str(result.status_code),
            _ms(result.latency_ms),
            str(result.attempts),
            _ssl_days(result.ssl_expires_at, result.checked_at),
            escape(result.error) if result.error else "",
        )
    return table
