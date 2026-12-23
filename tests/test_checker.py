"""Integration tests for the HTTP checker (HTTP mocked with respx / httpx.MockTransport)."""

import asyncio
import time
from collections.abc import Mapping
from datetime import UTC, datetime

import httpx
import pytest
import respx

from tests.factories import T0, URL, SleepRecorder, make_service
from uptime_monitor.core.checker import HttpChecker, backoff_delay, extract_ssl_expiry


def checker_for(client: httpx.AsyncClient, sleep: SleepRecorder | None = None) -> HttpChecker:
    return HttpChecker(client, sleep=sleep or SleepRecorder(), clock=lambda: T0)


async def test_successful_check(respx_mock: respx.MockRouter, client: httpx.AsyncClient) -> None:
    respx_mock.get(URL).respond(200, text="ok")

    result = await checker_for(client).check(make_service())

    assert result.success
    assert result.status_code == 200
    assert result.error is None
    assert result.attempts == 1
    assert result.checked_at == T0
    assert result.latency_ms is not None
    assert result.latency_ms >= 0


async def test_sends_explicit_and_custom_headers(
    respx_mock: respx.MockRouter, client: httpx.AsyncClient
) -> None:
    route = respx_mock.get(URL).respond(200)

    await checker_for(client).check(make_service(headers={"X-Probe": "1"}))

    request = route.calls.last.request
    assert request.headers["user-agent"] == "uptime-monitor-tests"
    assert request.headers["x-probe"] == "1"


async def test_unexpected_status_is_retried_with_exponential_backoff(
    respx_mock: respx.MockRouter, client: httpx.AsyncClient
) -> None:
    route = respx_mock.get(URL).respond(503)
    sleep = SleepRecorder()

    result = await checker_for(client, sleep).check(
        make_service(retries=3, backoff_base_seconds=0.5)
    )

    assert not result.success
    assert result.status_code == 503
    assert result.attempts == 4
    assert route.call_count == 4
    assert sleep.delays == [0.5, 1.0, 2.0]
    assert result.error == "HTTP 503 inesperado (esperado: 200)"


async def test_transient_failure_recovers_within_retries(
    respx_mock: respx.MockRouter, client: httpx.AsyncClient
) -> None:
    respx_mock.get(URL).mock(side_effect=[httpx.Response(502), httpx.Response(200)])

    result = await checker_for(client).check(make_service(retries=2))

    assert result.success
    assert result.attempts == 2


async def test_expected_status_list(
    respx_mock: respx.MockRouter, client: httpx.AsyncClient
) -> None:
    respx_mock.get(URL).respond(204)

    result = await checker_for(client).check(make_service(expected_status=[200, 204]))

    assert result.success
    assert result.status_code == 204


async def test_keyword_found(respx_mock: respx.MockRouter, client: httpx.AsyncClient) -> None:
    respx_mock.get(URL).respond(200, html="<h1>Status: operational</h1>")

    result = await checker_for(client).check(make_service(keyword="operational"))

    assert result.success


async def test_keyword_missing_fails(
    respx_mock: respx.MockRouter, client: httpx.AsyncClient
) -> None:
    respx_mock.get(URL).respond(200, html="<h1>Maintenance</h1>")

    result = await checker_for(client).check(make_service(keyword="operational"))

    assert not result.success
    assert result.status_code == 200
    assert result.error == "Palabra clave 'operational' no encontrada en la respuesta"


async def test_head_method(respx_mock: respx.MockRouter, client: httpx.AsyncClient) -> None:
    route = respx_mock.head(URL).respond(200)

    result = await checker_for(client).check(make_service(method="HEAD"))

    assert result.success
    assert route.called


@pytest.mark.parametrize(
    ("exception", "expected_error"),
    [
        (httpx.ConnectTimeout("timed out"), "Timeout tras 10s"),
        (httpx.ReadTimeout("timed out"), "Timeout tras 10s"),
        (httpx.ConnectError("Name or service not known"), "Error de conexión: Name or service"),
        (httpx.RemoteProtocolError("Server disconnected"), "RemoteProtocolError: Server"),
    ],
)
async def test_network_errors_are_reported(
    respx_mock: respx.MockRouter,
    client: httpx.AsyncClient,
    exception: Exception,
    expected_error: str,
) -> None:
    respx_mock.get(URL).mock(side_effect=exception)

    result = await checker_for(client).check(make_service(timeout_seconds=10))

    assert not result.success
    assert result.status_code is None
    assert result.error is not None
    assert result.error.startswith(expected_error)


async def test_hard_timeout_bounds_slow_responses() -> None:
    async def slow(_request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(5)
        return httpx.Response(200)

    async with httpx.AsyncClient(transport=httpx.MockTransport(slow)) as client:
        started = time.perf_counter()
        result = await checker_for(client).check(make_service(timeout_seconds=0.05))

    assert not result.success
    assert result.error == "Timeout tras 0.05s"
    assert time.perf_counter() - started < 2


async def test_check_many_respects_concurrency_limit() -> None:
    active = peak = 0

    async def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.02)
        active -= 1
        return httpx.Response(200)

    services = [make_service(name=f"svc-{i}", url=f"https://svc{i}.example.com") for i in range(6)]
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        results = await HttpChecker(client, concurrency=2).check_many(services)

    assert peak == 2
    assert [r.service_name for r in results] == [s.name for s in services]
    assert all(r.success for r in results)


@pytest.mark.parametrize(
    ("base", "attempt", "expected"),
    [(0.5, 1, 0.5), (0.5, 2, 1.0), (0.5, 3, 2.0), (1.0, 10, 30.0), (0.0, 3, 0.0)],
)
def test_backoff_delay(base: float, attempt: int, expected: float) -> None:
    assert backoff_delay(base, attempt) == expected


# ------------------------------------------------------------------ SSL certificate expiry


class FakeSSLObject:
    def __init__(self, cert: Mapping[str, object]) -> None:
        self._cert = dict(cert)

    def getpeercert(self) -> dict[str, object]:
        return self._cert


class FakeNetworkStream:
    def __init__(self, ssl_object: object) -> None:
        self._ssl_object = ssl_object

    def get_extra_info(self, name: str) -> object:
        return self._ssl_object if name == "ssl_object" else None


def test_extract_ssl_expiry_from_peer_certificate() -> None:
    cert = {"notAfter": "Jun  1 12:00:00 2026 GMT"}
    response = httpx.Response(
        200, extensions={"network_stream": FakeNetworkStream(FakeSSLObject(cert))}
    )

    assert extract_ssl_expiry(response) == datetime(2026, 6, 1, 12, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    "extensions",
    [
        {},  # no network stream (e.g. mocked transport)
        {"network_stream": FakeNetworkStream(None)},  # plain HTTP
        {"network_stream": FakeNetworkStream(FakeSSLObject({}))},  # unverified certificate
    ],
)
def test_extract_ssl_expiry_unavailable(extensions: dict[str, object]) -> None:
    assert extract_ssl_expiry(httpx.Response(200, extensions=extensions)) is None
