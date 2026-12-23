"""Live list of monitored services, editable at runtime and persisted to ``config.yaml``.

The dashboard adds and removes services through the API and the monitor follows the changes
without a restart (it subscribes to :class:`ServiceCatalog`). ``config.yaml`` stays the single
source of truth:

* every change re-reads the file, so edits made by hand in the meantime are kept;
* only its ``services:`` block is rewritten, so the comments and the ``monitor``/``defaults``
  sections are preserved, as are its line endings;
* the new file is written next to the old one and swapped in with :func:`os.replace`, so a
  crash never leaves a half-written configuration behind.
"""

import contextlib
import logging
import os
import re
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml
from pydantic import ValidationError

from uptime_monitor.config import AppConfig, ConfigError, parse_config_text, validate_config
from uptime_monitor.domain.models import CheckPolicy, ServiceConfig

logger = logging.getLogger(__name__)

NAME_MAX_LENGTH = 64
_UTF8_BOM = "\ufeff"
_SERVICES_KEY = re.compile(r"^services\s*:")
_TOP_LEVEL_KEY = re.compile(r"^[A-Za-z_][\w-]*\s*:")
_NAME_UNSAFE = re.compile(r"[^A-Za-z0-9 _.\-]+")
_MANAGED_NOTE = "# Esta lista también se edita desde el dashboard (botón + y papelera)."
_EMPTY_NOTE = "# añade enlaces con el botón + del dashboard"

Listener = Callable[[], None]


class ServiceCatalogError(Exception):
    """A change to the service list was refused. The message is safe to show to the user."""


class ServiceExistsError(ServiceCatalogError):
    pass


class ServiceNotFoundError(ServiceCatalogError):
    pass


class CatalogReadOnlyError(ServiceCatalogError):
    pass


def normalize_url(url: str) -> str:
    """Trim the URL and default to ``https://`` when no scheme was typed."""
    url = url.strip()
    return url if "://" in url else f"https://{url}"


def derive_name(url: str) -> str:
    """Name from a URL's host: ``https://www.example.com:8443/x`` -> ``example.com-8443``."""
    parts = urlsplit(url)
    host = (parts.hostname or "").removeprefix("www.")
    with contextlib.suppress(ValueError):  # an invalid port is reported by URL validation
        if parts.port is not None:
            host = f"{host}-{parts.port}"
    name = _NAME_UNSAFE.sub("-", host).strip(" -_.")
    return name[: NAME_MAX_LENGTH - 4] or "servicio"


def unique_name(base: str, taken: set[str]) -> str:
    """``base``, or ``base-2``, ``base-3``... if the name is already used (case-insensitive)."""
    if base.casefold() not in taken:
        return base
    suffix = 2
    while f"{base}-{suffix}".casefold() in taken:
        suffix += 1
    return f"{base}-{suffix}"


def render_services_block(services: list[dict[str, Any]]) -> str:
    if not services:
        return f"services: []  {_EMPTY_NOTE}\n"
    body = yaml.safe_dump(
        services, allow_unicode=True, sort_keys=False, default_flow_style=False, width=4096
    )
    indented = "".join(f"  {line}" if line.strip() else line for line in body.splitlines(True))
    return f"services:\n  {_MANAGED_NOTE}\n{indented}"


def replace_services_block(text: str, services: list[dict[str, Any]]) -> str:
    """Return ``text`` with its top-level ``services:`` block replaced (or appended)."""
    newline = "\r\n" if "\r\n" in text else "\n"
    block = render_services_block(services).replace("\n", newline)
    lines = text.splitlines(keepends=True)
    start = next((i for i, line in enumerate(lines) if _SERVICES_KEY.match(line)), None)
    if start is None:
        if not text.strip():
            return block
        separator = "" if text.endswith(("\n", "\r")) else newline
        return f"{text}{separator}{newline}{block}"

    end = next(
        (i for i in range(start + 1, len(lines)) if _TOP_LEVEL_KEY.match(lines[i])), len(lines)
    )
    # Column-0 comments and blank lines after the list belong to what follows (the next key,
    # or notes and commented-out services at the end of the file): keep them.
    while end > start + 1 and (not lines[end - 1].strip() or lines[end - 1].startswith("#")):
        end -= 1
    rest = lines[end:]
    gap = newline if rest and rest[0].strip() else ""
    return "".join(lines[:start]) + block + gap + "".join(rest)


def _service_error(exc: ValidationError) -> str:
    fields = {str(error["loc"][0]) for error in exc.errors(include_input=False) if error["loc"]}
    if "url" in fields:
        return "La URL no es válida: usa una dirección web como https://ejemplo.com."
    if "name" in fields:
        return (
            "El nombre no es válido: empieza por una letra o un número y usa solo letras, "
            f"números, espacios, '.', '_' o '-' (máximo {NAME_MAX_LENGTH})."
        )
    return "El enlace no es válido."


class ServiceCatalog:
    """The current :class:`AppConfig`; editable when it is backed by a ``config.yaml`` path.

    Thread-safe: the API changes it from worker threads while the monitor reads it from the
    event loop. Listeners are called after every successful change, in the caller's thread.
    """

    def __init__(self, config: AppConfig, path: Path | None = None) -> None:
        self._config = config
        self._path = path
        self._lock = threading.Lock()
        self._listeners: list[Listener] = []

    @property
    def config(self) -> AppConfig:
        return self._config

    @property
    def services(self) -> tuple[ServiceConfig, ...]:
        return self._config.services

    @property
    def editable(self) -> bool:
        return self._path is not None

    def get(self, name: str) -> ServiceConfig | None:
        wanted = name.casefold()
        return next((s for s in self._config.services if s.name.casefold() == wanted), None)

    def subscribe(self, listener: Listener) -> Callable[[], None]:
        """Call ``listener`` after every change; returns a function that unsubscribes it."""
        self._listeners.append(listener)

        def unsubscribe() -> None:
            with contextlib.suppress(ValueError):
                self._listeners.remove(listener)

        return unsubscribe

    def add(self, url: str, name: str | None = None) -> ServiceConfig:
        """Add a service checked with the ``defaults`` policy; returns it."""
        with self._lock:
            data, text, bom = self._read()
            services = self._raw_services(data)
            taken = {str(entry.get("name", "")).casefold() for entry in services}
            hosts = {
                str(entry.get("name", "")).casefold()
                for entry in data.get("hosts") or []
                if isinstance(entry, dict)
            }
            url = normalize_url(url)
            if not (name and name.strip()):
                name = unique_name(derive_name(url), taken | hosts)
            name = name.strip()
            if name.casefold() in taken:
                raise ServiceExistsError(f"Ya hay un enlace llamado «{name}».")
            if name.casefold() in hosts:  # names are unique across services and hosts
                raise ServiceExistsError(f"Ya hay un equipo llamado «{name}».")
            entry: dict[str, Any] = {"name": name, "url": url}
            self._check_entry(data, entry)
            config = self._save(data, [*services, entry], text, bom)
        logger.info("Service added", extra={"service": name})
        self._notify()
        return next(s for s in config.services if s.name == name)

    def remove(self, name: str) -> str:
        """Remove the service called ``name`` (case-insensitive); returns its exact name."""
        with self._lock:
            data, text, bom = self._read()
            services = self._raw_services(data)
            wanted = name.casefold()
            removed = [e for e in services if str(e.get("name", "")).casefold() == wanted]
            if not removed:
                raise ServiceNotFoundError(f"No hay ningún enlace llamado «{name}».")
            keep = [e for e in services if e not in removed]
            self._save(data, keep, text, bom)
            exact = str(removed[0]["name"])
        logger.info("Service removed", extra={"service": exact})
        self._notify()
        return exact

    # ------------------------------------------------------------------ internals

    def _read(self) -> tuple[dict[str, Any], str, bool]:
        if self._path is None:
            raise CatalogReadOnlyError("La edición de enlaces está desactivada.")
        try:
            text = self._path.read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise ServiceCatalogError(f"No se pudo leer {self._path.name}: {exc}") from None
        bom = text.startswith(_UTF8_BOM)
        text = text.removeprefix(_UTF8_BOM)
        try:
            data = parse_config_text(text, self._path.name)
        except ConfigError as exc:
            raise ServiceCatalogError(f"Corrige {self._path.name} antes de editar: {exc}") from None
        return data, text, bom

    def _raw_services(self, data: dict[str, Any]) -> list[dict[str, Any]]:
        services = data.get("services") or []
        if not isinstance(services, list) or not all(isinstance(e, dict) for e in services):
            raise ServiceCatalogError(
                f"La sección 'services' de {self._path_name} debe ser una lista de servicios."
            )
        return services

    @staticmethod
    def _check_entry(data: dict[str, Any], entry: dict[str, Any]) -> None:
        """Validate the new entry alone first, for an error message about what was typed."""
        defaults = data.get("defaults") or {}
        try:
            policy = CheckPolicy.model_validate(defaults).model_dump()
        except ValidationError:
            return  # broken defaults: _save reports the file's own errors
        try:
            ServiceConfig.model_validate({**policy, **entry})
        except ValidationError as exc:
            raise ServiceCatalogError(_service_error(exc)) from None

    def _save(
        self, data: dict[str, Any], services: list[dict[str, Any]], text: str, bom: bool
    ) -> AppConfig:
        if self._path is None:
            raise CatalogReadOnlyError("La edición de enlaces está desactivada.")
        try:
            config = validate_config({**data, "services": services}, self._path.name)
        except ConfigError as exc:
            raise ServiceCatalogError(f"Corrige {self._path.name} antes de editar: {exc}") from None
        content = (_UTF8_BOM if bom else "") + replace_services_block(text, services)
        temporary = self._path.with_name(f".{self._path.name}.{os.getpid()}.tmp")
        try:
            temporary.write_bytes(content.encode("utf-8"))
            temporary.replace(self._path)
        except OSError as exc:
            temporary.unlink(missing_ok=True)
            raise ServiceCatalogError(f"No se pudo guardar {self._path.name}: {exc}") from None
        self._config = config
        return config

    @property
    def _path_name(self) -> str:
        return self._path.name if self._path is not None else "config.yaml"

    def _notify(self) -> None:
        for listener in list(self._listeners):
            try:
                listener()
            except Exception:
                logger.exception("Service catalog listener failed")
