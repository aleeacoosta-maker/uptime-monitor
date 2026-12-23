"""Read a host's resources from the REST API of Glances (https://github.com/nicolargo/glances).

Glances runs on the host (CasaOS and ZimaOS ship it as an app, in web server mode on port
61208) and serves one JSON document per plugin under ``/api/<version>/<plugin>``. API v4 is tried
first, then v5 and v3; the first that answers is remembered per host. Plugin shapes differ a
little between versions (v5 wraps lists in ``{"data": [...]}``, reports the uptime in seconds
instead of text), so parsing is lenient: a missing or odd field becomes ``None``, never a crash.

Every request has explicit headers and a timeout, and the whole sample is bounded by the
host's ``timeout_seconds``. Error messages are short, in Spanish and free of credentials.
"""

import asyncio
import math
import re
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
from typing import Any

import httpx
from pydantic import SecretStr

from uptime_monitor.config import read_secret
from uptime_monitor.domain.hosts import DiskUsage, HostConfig, HostSample
from uptime_monitor.domain.models import utc_now

API_VERSIONS = (4, 5, 3)
MAX_BODY_BYTES = 1 << 20  # a plugin document is a few KB; refuse anything absurd
MAX_DISKS = 20
MIN_DISK_BYTES = 1 << 30  # smaller filesystems are system partitions (boot, overlay…)
REQUIRED_PLUGINS = ("cpu", "mem")
OPTIONAL_PLUGINS = ("fs", "sensors", "load", "uptime", "system")

# Filesystems that are not disks, and mount points of files a container gets bind-mounted
# (/etc/hosts…) or of the system itself, which would show up as duplicate "disks".
PSEUDO_FILESYSTEMS = frozenset(
    {
        "autofs",
        "cgroup",
        "cgroup2",
        "configfs",
        "debugfs",
        "devpts",
        "devtmpfs",
        "efivarfs",
        "fusectl",
        "mqueue",
        "nsfs",
        "proc",
        "pstore",
        "ramfs",
        "securityfs",
        "squashfs",
        "sysfs",
        "tmpfs",
        "tracefs",
    }
)
HIDDEN_MOUNTS = ("/boot", "/dev", "/etc", "/proc", "/run", "/sys")
CONTAINER_ID = re.compile(r"^[0-9a-f]{12}$")  # the hostname Glances reports inside Docker
UPTIME_TEXT = re.compile(r"^(?:(\d+)\s+days?,\s*)?(\d+):(\d{2}):(\d{2})")
CELSIUS_UNITS = frozenset({"C", "°C"})
FAHRENHEIT_UNITS = frozenset({"F", "°F"})

SecretReader = Callable[[str], SecretStr | None]


class GlancesError(Exception):
    """The host cannot be read. The message is safe to show and to log."""


# ------------------------------------------------------------------------------------ parsing


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value) if math.isfinite(value) else None


def _whole(value: Any) -> int | None:
    number = _number(value)
    return None if number is None or number < 0 else int(number)


def _text(value: Any, limit: int = 120) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value[:limit] or None


def _items(payload: Any) -> list[dict[str, Any]]:
    """List plugins: a plain list in v3/v4, ``{"data": [...]}`` in v5."""
    if isinstance(payload, dict):
        payload = payload.get("data")
    if not isinstance(payload, list):
        return []
    return [item for item in payload if isinstance(item, dict)]


def _mapping(payload: Any) -> dict[str, Any]:
    return payload if isinstance(payload, dict) else {}


def parse_uptime(payload: Any) -> float | None:
    """``{"seconds": 6113}`` (v5), ``"3 days, 2:03:04"`` (v3/v4) or a number -> seconds."""
    if isinstance(payload, dict):
        payload = payload.get("seconds")
    number = _number(payload)
    if number is not None:
        return number if number >= 0 else None
    if isinstance(payload, str):
        match = UPTIME_TEXT.match(payload.strip())
        if match:
            days, hours, minutes, seconds = (int(group or 0) for group in match.groups())
            return float(((days * 24 + hours) * 60 + minutes) * 60 + seconds)
    return None


def _hidden_mount(mount: str) -> bool:
    return any(mount == prefix or mount.startswith(f"{prefix}/") for prefix in HIDDEN_MOUNTS)


def parse_disks(payload: Any, wanted: tuple[str, ...] = ()) -> tuple[DiskUsage, ...]:
    """Real disks from the ``fs`` plugin.

    With ``wanted`` mount points (or device names), exactly those, in that order. Otherwise
    every filesystem of at least ``MIN_DISK_BYTES`` that is not virtual, without the same
    filesystem listed twice (bind mounts, a container's ``/`` and the host disk behind it):
    one entry per device and per (size, used) pair.

    Glances in Docker (the ZimaOS/CasaOS app) may see a host disk only through the files the
    container gets bind-mounted (``/etc/hosts``…). Such a disk is listed once, under its
    device name (``/dev/sda1``), since its mount point on the host is unknown.
    """
    disks: list[DiskUsage] = []
    behind: list[DiskUsage] = []  # hidden bind mounts: they name the device behind an overlay
    for item in _items(payload):
        mount = _text(item.get("mnt_point"), 255)
        total = _whole(item.get("size"))
        used = _whole(item.get("used"))
        if mount is None or not total or used is None:
            continue
        fs_type = _text(item.get("fs_type"), 32) or ""
        if not wanted and fs_type in PSEUDO_FILESYSTEMS:
            continue
        percent = _number(item.get("percent"))
        disk = DiskUsage(
            mount=mount,
            device=_text(item.get("device_name"), 255) or "",
            fs_type=fs_type,
            total_bytes=total,
            used_bytes=used,
            percent=round(percent if percent is not None else 100 * used / total, 1),
        )
        (behind if not wanted and _hidden_mount(mount) else disks).append(disk)
    if wanted:
        by_mount = {disk.mount: disk for disk in disks}
        for disk in disks:
            if _block_device(disk):
                by_mount.setdefault(disk.device, replace(disk, mount=disk.device))
        return tuple(by_mount[mount] for mount in wanted if mount in by_mount)

    kept: list[DiskUsage] = []
    for disk in sorted(disks, key=lambda disk: (len(disk.mount), disk.mount)):
        if disk.total_bytes >= MIN_DISK_BYTES and not _listed(disk, kept):
            kept.append(_real_device(disk, [*disks, *behind]))
    for disk in behind:  # host disks seen only through a container's bind mounts
        if _block_device(disk) and disk.total_bytes >= MIN_DISK_BYTES and not _listed(disk, kept):
            kept.append(replace(disk, mount=disk.device))
    return tuple(sorted(kept, key=lambda disk: disk.mount)[:MAX_DISKS])


def _block_device(disk: DiskUsage) -> bool:
    return disk.device.startswith("/dev/")


def _same_usage(disk: DiskUsage, other: DiskUsage) -> bool:
    return (disk.total_bytes, disk.used_bytes) == (other.total_bytes, other.used_bytes)


def _listed(disk: DiskUsage, kept: list[DiskUsage]) -> bool:
    return any(
        (disk.device and disk.device == other.device) or _same_usage(disk, other) for other in kept
    )


def _real_device(disk: DiskUsage, candidates: list[DiskUsage]) -> DiskUsage:
    """A container's ``/`` reports ``overlay``: name the block device behind it instead."""
    if _block_device(disk):
        return disk
    for other in candidates:
        if _block_device(other) and _same_usage(disk, other):
            return replace(disk, device=other.device, fs_type=other.fs_type)
    return disk


def parse_temperature(payload: Any) -> tuple[float | None, str | None]:
    """Hottest temperature sensor (``type`` ``temperature_*``) in °C, and its label."""
    best: tuple[float, str | None] | None = None
    for item in _items(payload):
        kind = item.get("type")
        value = _number(item.get("value"))
        if not isinstance(kind, str) or not kind.startswith("temperature") or value is None:
            continue
        unit = item.get("unit")
        if unit in FAHRENHEIT_UNITS:
            value = (value - 32) * 5 / 9
        elif unit is not None and unit not in CELSIUS_UNITS:
            continue
        if not 0 < value < 150:  # unplugged sensors report 0 or absurd values
            continue
        if best is None or value > best[0]:
            best = (round(value, 1), _text(item.get("label"), 64))
    return (None, None) if best is None else best


def _in_container(system: dict[str, Any]) -> bool:
    hostname = _text(system.get("hostname"), 64)
    return hostname is not None and CONTAINER_ID.match(hostname) is not None


def _os_name(system: dict[str, Any]) -> str | None:
    parts = [_text(system.get("os_name")), _text(system.get("os_version"))]
    kernel = " ".join(part for part in parts if part) or None
    if _in_container(system):
        # The distro is the Glances image's (Alpine…), not the host's; the kernel is shared.
        return kernel
    return _text(system.get("hr_name")) or _text(system.get("linux_distro")) or kernel


def _hostname(system: dict[str, Any]) -> str | None:
    return None if _in_container(system) else _text(system.get("hostname"), 64)


def parse_sample(
    host: HostConfig,
    sampled_at: datetime,
    plugins: dict[str, Any],
    *,
    latency_ms: float | None = None,
) -> HostSample:
    """Build a :class:`HostSample` from plugin documents (``None`` = plugin unavailable)."""
    cpu = _mapping(plugins.get("cpu"))
    mem = _mapping(plugins.get("mem"))
    load = _mapping(plugins.get("load"))
    system = _mapping(plugins.get("system"))
    temperature, temperature_label = parse_temperature(plugins.get("sensors"))
    cpu_percent = _number(cpu.get("total"))
    memory_percent = _number(mem.get("percent"))
    return HostSample(
        host_name=host.name,
        sampled_at=sampled_at,
        reachable=True,
        latency_ms=None if latency_ms is None else round(latency_ms, 1),
        hostname=_hostname(system),
        os_name=_os_name(system),
        uptime_seconds=parse_uptime(plugins.get("uptime")),
        cpu_percent=None if cpu_percent is None else round(min(cpu_percent, 100.0), 1),
        cpu_cores=_whole(cpu.get("cpucore")) or _whole(load.get("cpucore")),
        load_1m=_number(load.get("min1")),
        memory_percent=None if memory_percent is None else round(memory_percent, 1),
        memory_used_bytes=_whole(mem.get("used")),
        memory_total_bytes=_whole(mem.get("total")),
        temperature_c=temperature,
        temperature_label=temperature_label,
        disks=parse_disks(plugins.get("fs"), host.disks),
    )


# ------------------------------------------------------------------------------------ client


def describe_error(exc: Exception, timeout_seconds: float) -> str:
    """Short, URL-free description of a failed sample."""
    if isinstance(exc, GlancesError):
        return str(exc)
    if isinstance(exc, TimeoutError | httpx.TimeoutException):
        return f"Sin respuesta en {timeout_seconds:g} s"
    if isinstance(exc, httpx.ConnectError):
        return "No responde: el equipo está apagado o Glances no está en marcha"
    if isinstance(exc, httpx.HTTPError):
        return f"Error de conexión ({type(exc).__name__})"
    return type(exc).__name__


class GlancesClient:
    """Samples hosts through their Glances API. Never raises: failures become samples."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        secrets: SecretReader = read_secret,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self._client = client
        self._secrets = secrets
        self._clock = clock
        self._versions: dict[str, int] = {}
        self._passwords: dict[str, SecretStr | None] = {}

    async def sample(self, host: HostConfig) -> HostSample:
        sampled_at = self._clock()
        started = time.perf_counter()
        try:
            async with asyncio.timeout(host.timeout_seconds):
                plugins = await self._collect(host)
        except (GlancesError, TimeoutError, httpx.HTTPError) as exc:
            return HostSample(
                host_name=host.name,
                sampled_at=sampled_at,
                reachable=False,
                error=describe_error(exc, host.timeout_seconds),
            )
        latency_ms = (time.perf_counter() - started) * 1000
        return parse_sample(host, sampled_at, plugins, latency_ms=latency_ms)

    def _auth(self, host: HostConfig) -> httpx.BasicAuth | None:
        if host.password_env is None:
            return None
        if host.password_env not in self._passwords:
            self._passwords[host.password_env] = self._secrets(host.password_env)
        password = self._passwords[host.password_env]
        if password is None:
            raise GlancesError(
                f"Falta la contraseña de Glances: define {host.password_env} en .env"
            )
        return httpx.BasicAuth(host.username, password.get_secret_value())

    async def _collect(self, host: HostConfig) -> dict[str, Any]:
        auth = self._auth(host)
        version, cpu = await self._detect_version(host, auth)
        names = ("mem", *OPTIONAL_PLUGINS)
        documents = await asyncio.gather(
            *(self._plugin(host, auth, version, name, required=name == "mem") for name in names)
        )
        return {"cpu": cpu, **dict(zip(names, documents, strict=True))}

    async def _detect_version(
        self, host: HostConfig, auth: httpx.BasicAuth | None
    ) -> tuple[int, Any]:
        """API version of the host (cached) and its ``cpu`` document, fetched on the way."""
        known = self._versions.get(host.name)
        candidates = (known,) if known is not None else API_VERSIONS
        for version in candidates:
            response = await self._get(host, auth, version, "cpu")
            if response.status_code == 404:
                continue
            document = self._decode(response, "cpu", required=True)
            self._versions[host.name] = version
            return version, document
        if known is not None:  # Glances was upgraded: detect again on the next sample
            del self._versions[host.name]
            raise GlancesError("La API de Glances ha cambiado; se volverá a detectar")
        raise GlancesError("No parece Glances: no responde /api/4, /api/5 ni /api/3")

    async def _plugin(
        self,
        host: HostConfig,
        auth: httpx.BasicAuth | None,
        version: int,
        name: str,
        *,
        required: bool,
    ) -> Any:
        response = await self._get(host, auth, version, name)
        return self._decode(response, name, required=required)

    async def _get(
        self, host: HostConfig, auth: httpx.BasicAuth | None, version: int, plugin: str
    ) -> httpx.Response:
        base = str(host.url).rstrip("/")
        response = await self._client.get(
            f"{base}/api/{version}/{plugin}",
            auth=auth if auth is not None else httpx.USE_CLIENT_DEFAULT,
            headers={"Accept": "application/json"},
            timeout=host.timeout_seconds,
        )
        if response.status_code in (401, 403):
            if auth is None:
                raise GlancesError(
                    f"Glances pide contraseña (HTTP {response.status_code}): configura password_env"
                )
            raise GlancesError(f"Glances rechaza la contraseña (HTTP {response.status_code})")
        if response.status_code == 429:
            raise GlancesError("Glances bloquea las peticiones por demasiados fallos (HTTP 429)")
        return response

    @staticmethod
    def _decode(response: httpx.Response, plugin: str, *, required: bool) -> Any:
        if not response.is_success:
            if required:
                raise GlancesError(f"HTTP {response.status_code} al leer {plugin}")
            return None
        if len(response.content) > MAX_BODY_BYTES:
            raise GlancesError(f"Respuesta demasiado grande al leer {plugin}")
        try:
            return response.json()
        except ValueError:
            if required:
                raise GlancesError(
                    "La respuesta no es JSON: ¿es la dirección de Glances (puerto 61208)?"
                ) from None
            return None
