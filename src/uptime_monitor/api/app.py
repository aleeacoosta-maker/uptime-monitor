"""FastAPI application: dashboard, JSON API, health check and Prometheus metrics.

Endpoints are plain ``def`` functions: FastAPI runs them in its threadpool, so the blocking
SQLite reads never stall the event loop shared with the monitor.

Adding or removing services (``POST``/``DELETE /api/services``) changes ``config.yaml``, so it
is only accepted from the dashboard on this machine: the client must be a loopback address, the
``Host`` must be a loopback name (DNS rebinding) and the browser's ``Origin`` must be the API's
own (cross-site requests). ``UPTIME_API_READ_ONLY=true`` turns it off altogether.
"""

import ipaddress
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from uptime_monitor import __version__
from uptime_monitor.api.metrics import CONTENT_TYPE as METRICS_CONTENT_TYPE
from uptime_monitor.api.metrics import render_metrics
from uptime_monitor.api.schemas import HealthResponse, StatusResponse
from uptime_monitor.catalog import (
    CatalogReadOnlyError,
    ServiceCatalog,
    ServiceCatalogError,
    ServiceExistsError,
    ServiceNotFoundError,
)
from uptime_monitor.config import AppConfig
from uptime_monitor.core.reporting import build_host_summaries, build_summaries
from uptime_monitor.domain.models import utc_now
from uptime_monitor.storage.repository import SQLiteRepository

STATIC_DIR = Path(__file__).parent / "static"

CONTENT_SECURITY_POLICY = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
)
# Swagger UI loads its assets from a CDN, so the strict CSP is not applied to it.
_CSP_EXEMPT_PREFIXES = ("/docs", "/openapi.json")
_LOOPBACK_NAMES = frozenset({"localhost"})
_SAME_SITE_FETCHES = frozenset({"same-origin", "none"})


class ServiceCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: str = Field(min_length=1, max_length=2083, description="https:// is added if missing")
    name: str | None = Field(default=None, max_length=64, description="Derived from the host")


class ServiceCreated(BaseModel):
    name: str
    url: str


def _is_loopback(host: str | None) -> bool:
    if not host:
        return False
    host = host.strip("[]").lower()
    if host in _LOOPBACK_NAMES:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _host_name(host_header: str) -> str | None:
    """``127.0.0.1:8080`` -> ``127.0.0.1``; ``[::1]:8080`` -> ``::1``."""
    try:
        return urlsplit(f"//{host_header}").hostname
    except ValueError:
        return None


def is_local_request(request: Request) -> bool:
    """The client and the ``Host`` it asked for are both this machine."""
    client = request.client.host if request.client else None
    host = _host_name(request.headers.get("host", ""))
    return _is_loopback(client) and _is_loopback(host)


def is_same_origin(request: Request) -> bool:
    """The browser says the request comes from the API's own pages."""
    fetch_site = request.headers.get("sec-fetch-site")
    if fetch_site is not None and fetch_site not in _SAME_SITE_FETCHES:
        return False
    origin = request.headers.get("origin")
    return origin == f"{request.url.scheme}://{request.headers.get('host', '')}"


def create_app(
    config: AppConfig | ServiceCatalog,
    repository: SQLiteRepository,
    *,
    clock: Callable[[], datetime] = utc_now,
) -> FastAPI:
    catalog = config if isinstance(config, ServiceCatalog) else ServiceCatalog(config)
    app = FastAPI(
        title="uptime-monitor",
        version=__version__,
        description=(
            "Estado, uptime y latencia de los servicios monitorizados, y CPU, RAM, discos y "
            "temperatura de los equipos (leídos de Glances)."
        ),
        redoc_url=None,
    )
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    @app.middleware("http")
    async def security_headers(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        if request.url.path == "/" or request.url.path.startswith("/static/"):
            # Revalidate on every load (a 304 when unchanged), so an updated monitor never runs
            # with a dashboard script the browser kept from the previous version.
            response.headers.setdefault("Cache-Control", "no-cache")
        if not request.url.path.startswith(_CSP_EXEMPT_PREFIXES):
            response.headers.setdefault("Content-Security-Policy", CONTENT_SECURITY_POLICY)
            response.headers.setdefault("X-Frame-Options", "DENY")
        return response

    def require_local_edit(request: Request) -> None:
        if not catalog.editable:
            raise HTTPException(403, "La edición de enlaces está desactivada.")
        if not is_local_request(request):
            raise HTTPException(403, "Los enlaces solo se pueden editar desde este equipo.")
        if not is_same_origin(request):
            raise HTTPException(403, "Petición rechazada: no viene del dashboard.")

    local_edit = [Depends(require_local_edit)]

    @app.get("/", include_in_schema=False)
    def dashboard() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"})

    @app.get("/api/status", tags=["status"])
    def status(
        request: Request,
        incidents: int = Query(default=20, ge=0, le=200, description="Recent incidents to list"),
    ) -> StatusResponse:
        now = clock()
        summaries = build_summaries(repository, catalog.services, now)
        return StatusResponse.build(
            summaries,
            repository.recent_incidents(incidents),
            now,
            hosts=build_host_summaries(repository, catalog.config.hosts, now),
            editable=catalog.editable and is_local_request(request),
        )

    @app.post(
        "/api/services",
        tags=["services"],
        status_code=201,
        dependencies=local_edit,
        responses={403: {}, 409: {}, 422: {}},
    )
    def add_service(body: ServiceCreate) -> ServiceCreated:
        """Add a service to ``config.yaml``; the monitor starts checking it at once."""
        try:
            service = catalog.add(body.url, body.name)
        except ServiceExistsError as exc:
            raise HTTPException(409, str(exc)) from None
        except CatalogReadOnlyError as exc:
            raise HTTPException(403, str(exc)) from None
        except ServiceCatalogError as exc:
            raise HTTPException(422, str(exc)) from None
        return ServiceCreated(name=service.name, url=str(service.url))

    @app.delete(
        "/api/services/{name}",
        tags=["services"],
        status_code=204,
        dependencies=local_edit,
        responses={403: {}, 404: {}, 422: {}},
    )
    def delete_service(name: str) -> Response:
        """Remove a service from ``config.yaml`` together with its history."""
        try:
            removed = catalog.remove(name)
        except ServiceNotFoundError as exc:
            raise HTTPException(404, str(exc)) from None
        except CatalogReadOnlyError as exc:
            raise HTTPException(403, str(exc)) from None
        except ServiceCatalogError as exc:
            raise HTTPException(422, str(exc)) from None
        repository.delete_service_data(removed)
        return Response(status_code=204)

    @app.get(
        "/health",
        tags=["ops"],
        response_model=HealthResponse,
        responses={503: {"model": HealthResponse, "description": "Database unavailable"}},
    )
    def health() -> JSONResponse:
        healthy = repository.ping()
        body = HealthResponse(
            status="ok" if healthy else "error", database=healthy, version=__version__
        )
        return JSONResponse(body.model_dump(), status_code=200 if healthy else 503)

    @app.get("/metrics", tags=["ops"], response_class=PlainTextResponse)
    def metrics() -> PlainTextResponse:
        now = clock()
        summaries = build_summaries(repository, catalog.services, now)
        hosts = build_host_summaries(repository, catalog.config.hosts, now)
        return PlainTextResponse(render_metrics(summaries, hosts), media_type=METRICS_CONTENT_TYPE)

    return app
