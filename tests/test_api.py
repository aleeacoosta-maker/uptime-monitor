"""FastAPI endpoints through TestClient."""

from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.factories import T0, make_result
from uptime_monitor import __version__
from uptime_monitor.api.app import create_app
from uptime_monitor.catalog import ServiceCatalog
from uptime_monitor.config import AppConfig, load_config
from uptime_monitor.storage.repository import SQLiteRepository

CONFIG = AppConfig.model_validate(
    {
        "services": [
            {"name": "api", "url": "https://api.example.com/health"},
            {"name": "web", "url": "https://web.example.com"},
            {"name": "new", "url": "https://new.example.com"},
        ]
    }
)


@pytest.fixture
def seeded(repository: SQLiteRepository) -> SQLiteRepository:
    for minutes in (30, 20, 10):
        repository.save_check(
            make_result(
                at=T0 - timedelta(minutes=minutes),
                latency_ms=100 + minutes,
                ssl_expires_at=T0 + timedelta(days=40),
            )
        )
    repository.save_check(
        make_result(service_name="web", at=T0 - timedelta(minutes=5), success=False)
    )
    repository.open_incident("web", T0 - timedelta(minutes=5), "HTTP 503")
    return repository


@pytest.fixture
def api(seeded: SQLiteRepository) -> Iterator[TestClient]:
    with TestClient(create_app(CONFIG, seeded, clock=lambda: T0)) as client:
        yield client


def test_health_ok(api: TestClient) -> None:
    response = api.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "database": True, "version": __version__}


def test_health_reports_database_failure(api: TestClient, seeded: SQLiteRepository) -> None:
    seeded.close()

    response = api.get("/health")

    assert response.status_code == 503
    assert response.json()["database"] is False


def test_status_payload(api: TestClient) -> None:
    response = api.get("/api/status")

    assert response.status_code == 200
    body = response.json()
    assert body["overall"] == "down"
    services = {service["name"]: service for service in body["services"]}
    assert [s["status"] for s in services.values()] == ["up", "down", "unknown"]

    api_service = services["api"]
    assert api_service["uptime"] == {"last_24h": 100.0, "last_7d": 100.0, "last_30d": 100.0}
    assert api_service["latency"] == {"last_ms": 110.0, "avg_24h_ms": 120.0, "p95_24h_ms": 130.0}
    assert api_service["ssl"]["days_left"] == 40
    assert len(api_service["hourly_uptime"]) == 24
    assert api_service["hourly_uptime"][-1] == 100.0
    assert api_service["latency_history"] == [130.0, 120.0, 110.0]

    web = services["web"]
    assert web["open_incident"]["ongoing"] is True
    assert web["open_incident"]["duration_seconds"] == 300
    assert web["last_check"]["success"] is False
    assert web["latency_history"] == [None]

    assert services["new"]["last_check"] is None
    assert [incident["service_name"] for incident in body["recent_incidents"]] == ["web"]


def test_status_validates_query(api: TestClient) -> None:
    assert api.get("/api/status", params={"incidents": 500}).status_code == 422


def test_metrics_prometheus_format(api: TestClient) -> None:
    response = api.get("/metrics")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain; version=0.0.4")
    text = response.text
    assert "# TYPE uptime_monitor_service_up gauge" in text
    assert 'uptime_monitor_service_up{service="api"} 1' in text
    assert 'uptime_monitor_service_up{service="web"} 0' in text
    assert 'uptime_monitor_service_up{service="new"} -1' in text
    assert 'uptime_monitor_uptime_ratio{service="api",window="24h"} 1' in text
    assert 'uptime_monitor_response_time_p95_seconds{service="api",window="24h"} 0.13' in text
    assert 'uptime_monitor_incident_open{service="web"} 1' in text
    assert text.endswith("\n")


def test_dashboard_and_assets_with_security_headers(api: TestClient) -> None:
    page = api.get("/")
    script = api.get("/static/app.js")

    assert page.status_code == 200
    assert "<title>Uptime Monitor</title>" in page.text
    assert "default-src 'self'" in page.headers["content-security-policy"]
    assert page.headers["x-content-type-options"] == "nosniff"
    assert page.headers["x-frame-options"] == "DENY"
    assert script.status_code == 200
    assert "/api/status" in script.text
    # Always revalidated, so an updated monitor never runs with a cached old script.
    assert page.headers["cache-control"] == script.headers["cache-control"] == "no-cache"
    unchanged = api.get("/static/app.js", headers={"If-None-Match": script.headers["etag"]})
    assert unchanged.status_code == 304
    assert "cache-control" not in api.get("/api/status").headers


def test_openapi_docs_available(api: TestClient) -> None:
    assert api.get("/docs").status_code == 200
    assert "/api/status" in api.get("/openapi.json").json()["paths"]


# ---------------------------------------------------------------- adding and removing services

LOCAL = "http://127.0.0.1:8080"
SAME_ORIGIN = {"Origin": LOCAL, "Sec-Fetch-Site": "same-origin"}


@pytest.fixture
def catalog(tmp_path: Path) -> ServiceCatalog:
    path = tmp_path / "config.yaml"
    services = [{"name": s.name, "url": str(s.url)} for s in CONFIG.services]
    path.write_text(yaml.safe_dump({"services": services}), encoding="utf-8")
    return ServiceCatalog(load_config(path), path)


def local_client(
    app: FastAPI, *, base_url: str = LOCAL, client_ip: str = "127.0.0.1"
) -> TestClient:
    return TestClient(app, base_url=base_url, client=(client_ip, 50000))


@pytest.fixture
def editor(seeded: SQLiteRepository, catalog: ServiceCatalog) -> Iterator[TestClient]:
    with local_client(create_app(catalog, seeded, clock=lambda: T0)) as client:
        yield client


def test_status_says_whether_this_client_may_edit(api: TestClient, editor: TestClient) -> None:
    assert editor.get("/api/status").json()["editable"] is True
    assert api.get("/api/status").json()["editable"] is False  # in-memory config, remote host


def test_add_service_from_the_dashboard(editor: TestClient, catalog: ServiceCatalog) -> None:
    response = editor.post("/api/services", json={"url": "status.example.com"}, headers=SAME_ORIGIN)

    assert response.status_code == 201
    assert response.json() == {"name": "status.example.com", "url": "https://status.example.com/"}
    assert catalog.get("status.example.com") is not None
    names = [s["name"] for s in editor.get("/api/status").json()["services"]]
    assert names == ["api", "web", "new", "status.example.com"]


@pytest.mark.parametrize(
    ("body", "status", "detail"),
    [
        ({"url": "https://other.example.com", "name": "API"}, 409, "Ya hay un enlace"),
        ({"url": "ftp://files.example.com"}, 422, "La URL no es válida"),
        ({"url": "https://ok.example.com", "name": "a/b"}, 422, "El nombre no es válido"),
    ],
)
def test_add_service_errors_are_readable(
    editor: TestClient, body: dict[str, str], status: int, detail: str
) -> None:
    response = editor.post("/api/services", json=body, headers=SAME_ORIGIN)

    assert response.status_code == status
    assert response.json()["detail"].startswith(detail)


def test_delete_service_and_its_history(editor: TestClient, seeded: SQLiteRepository) -> None:
    response = editor.delete("/api/services/web", headers=SAME_ORIGIN)

    assert response.status_code == 204
    assert seeded.last_check("web") is None
    assert seeded.open_incidents() == []
    body = editor.get("/api/status").json()
    assert [s["name"] for s in body["services"]] == ["api", "new"]
    assert body["recent_incidents"] == []
    assert editor.delete("/api/services/web", headers=SAME_ORIGIN).status_code == 404


@pytest.mark.parametrize(
    ("base_url", "client_ip", "headers"),
    [
        pytest.param(LOCAL, "127.0.0.1", {}, id="no-origin"),
        pytest.param(LOCAL, "127.0.0.1", {"Origin": "https://evil.example"}, id="other-site"),
        pytest.param(
            LOCAL, "127.0.0.1", {**SAME_ORIGIN, "Sec-Fetch-Site": "cross-site"}, id="cross-site"
        ),
        pytest.param(
            "http://evil.example:8080",
            "127.0.0.1",
            {"Origin": "http://evil.example:8080"},
            id="dns-rebinding",
        ),
        pytest.param(LOCAL, "192.168.1.20", SAME_ORIGIN, id="another-machine"),
    ],
)
def test_edits_are_only_accepted_from_the_dashboard_on_this_machine(
    seeded: SQLiteRepository,
    catalog: ServiceCatalog,
    base_url: str,
    client_ip: str,
    headers: dict[str, str],
) -> None:
    app = create_app(catalog, seeded, clock=lambda: T0)
    with local_client(app, base_url=base_url, client_ip=client_ip) as client:
        added = client.post("/api/services", json={"url": "https://x.example"}, headers=headers)
        removed = client.delete("/api/services/api", headers=headers)

    assert (added.status_code, removed.status_code) == (403, 403)
    assert [s.name for s in catalog.services] == ["api", "web", "new"]


def test_edits_are_refused_when_read_only(seeded: SQLiteRepository) -> None:
    with local_client(create_app(CONFIG, seeded, clock=lambda: T0)) as client:
        response = client.post("/api/services", json={"url": "x.example"}, headers=SAME_ORIGIN)
        status = client.get("/api/status").json()

    assert response.status_code == 403
    assert "desactivada" in response.json()["detail"]
    assert status["editable"] is False
