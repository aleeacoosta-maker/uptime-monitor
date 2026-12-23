"""Asynchronous HTTP(S) checks.

A *check* is one or more *attempts*: failed attempts are retried with exponential backoff and
the check only fails once every attempt has failed. Concurrency is bounded per attempt with an
:class:`asyncio.Semaphore`, so a service sleeping between retries does not hold a slot.
"""

import asyncio
import logging
import ssl
import time
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime

import httpx

from uptime_monitor.domain.models import CheckResult, ServiceConfig, utc_now

logger = logging.getLogger(__name__)

MAX_BODY_BYTES = 1_048_576
MAX_BACKOFF_SECONDS = 30.0
MAX_ERROR_LENGTH = 300

SleepFn = Callable[[float], Awaitable[None]]
ClockFn = Callable[[], datetime]


def backoff_delay(base_seconds: float, attempt: int) -> float:
    """Delay before retrying after failed ``attempt`` (1-based): ``base * 2^(attempt-1)``."""
    return min(base_seconds * 2 ** (attempt - 1), MAX_BACKOFF_SECONDS)


def extract_ssl_expiry(response: httpx.Response) -> datetime | None:
    """Expiry date of the peer certificate of the connection that served ``response``.

    Reads the certificate from the live TLS socket (``network_stream`` extension), so no extra
    connection is needed. Returns ``None`` for plain HTTP or when it is not available.
    """
    stream = response.extensions.get("network_stream")
    if stream is None:
        return None
    ssl_object = stream.get_extra_info("ssl_object")
    getpeercert = getattr(ssl_object, "getpeercert", None)
    if not callable(getpeercert):
        return None
    cert = getpeercert()
    not_after = cert.get("notAfter") if isinstance(cert, dict) else None
    if not isinstance(not_after, str):
        return None
    return datetime.fromtimestamp(ssl.cert_time_to_seconds(not_after), tz=UTC)


def _describe_error(exc: Exception) -> str:
    detail = str(exc).strip() or type(exc).__name__
    if isinstance(exc, httpx.ConnectError):
        message = f"Error de conexión: {detail}"
    elif isinstance(exc, httpx.TooManyRedirects):
        message = "Demasiadas redirecciones"
    else:
        message = f"{type(exc).__name__}: {detail}"
    return message[:MAX_ERROR_LENGTH]


async def _read_limited(response: httpx.Response, limit: int) -> bytes:
    buffer = bytearray()
    async for chunk in response.aiter_bytes():
        buffer.extend(chunk)
        if len(buffer) >= limit:
            break
    return bytes(buffer[:limit])


@dataclass(frozen=True, slots=True)
class _Attempt:
    success: bool
    status_code: int | None = None
    latency_ms: float | None = None
    error: str | None = None
    ssl_expires_at: datetime | None = None


class HttpChecker:
    """Runs checks against services through a shared :class:`httpx.AsyncClient`."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        concurrency: int = 10,
        sleep: SleepFn = asyncio.sleep,
        clock: ClockFn = utc_now,
    ) -> None:
        self._client = client
        self._semaphore = asyncio.Semaphore(concurrency)
        self._sleep = sleep
        self._clock = clock

    async def check(self, service: ServiceConfig) -> CheckResult:
        """Check ``service``, retrying failed attempts with exponential backoff."""
        attempts = 1
        outcome = await self._attempt(service)
        while not outcome.success and attempts <= service.retries:
            delay = backoff_delay(service.backoff_base_seconds, attempts)
            logger.debug(
                "Attempt failed, retrying",
                extra={"service": service.name, "attempt": attempts, "retry_in_s": delay},
            )
            await self._sleep(delay)
            attempts += 1
            outcome = await self._attempt(service)
        return CheckResult(
            service_name=service.name,
            url=str(service.url),
            success=outcome.success,
            checked_at=self._clock(),
            status_code=outcome.status_code,
            latency_ms=outcome.latency_ms,
            error=outcome.error,
            ssl_expires_at=outcome.ssl_expires_at,
            attempts=attempts,
        )

    async def check_many(self, services: Iterable[ServiceConfig]) -> list[CheckResult]:
        """Check several services concurrently (bounded by the semaphore)."""
        return list(await asyncio.gather(*(self.check(service) for service in services)))

    async def _attempt(self, service: ServiceConfig) -> _Attempt:
        async with self._semaphore:
            started = time.perf_counter()
            try:
                # Hard upper bound for the whole attempt, on top of httpx's per-phase timeouts.
                async with asyncio.timeout(service.timeout_seconds):
                    return await self._request(service, started)
            except (TimeoutError, httpx.TimeoutException):
                return _Attempt(
                    success=False,
                    latency_ms=_elapsed_ms(started),
                    error=f"Timeout tras {service.timeout_seconds:g}s",
                )
            except httpx.HTTPError as exc:
                return _Attempt(success=False, error=_describe_error(exc))

    async def _request(self, service: ServiceConfig, started: float) -> _Attempt:
        async with self._client.stream(
            service.method,
            str(service.url),
            headers=service.headers,
            timeout=httpx.Timeout(service.timeout_seconds),
            follow_redirects=service.follow_redirects,
        ) as response:
            ssl_expires_at = extract_ssl_expiry(response)
            body = b""
            if service.keyword is not None:
                body = await _read_limited(response, MAX_BODY_BYTES)
            latency_ms = _elapsed_ms(started)

        status_code = response.status_code
        if status_code not in service.expected_status:
            expected = ", ".join(str(code) for code in service.expected_status)
            return _Attempt(
                success=False,
                status_code=status_code,
                latency_ms=latency_ms,
                error=f"HTTP {status_code} inesperado (esperado: {expected})",
                ssl_expires_at=ssl_expires_at,
            )
        if service.keyword is not None:
            text = body.decode(response.encoding or "utf-8", errors="replace")
            if service.keyword not in text:
                return _Attempt(
                    success=False,
                    status_code=status_code,
                    latency_ms=latency_ms,
                    error=f"Palabra clave {service.keyword!r} no encontrada en la respuesta",
                    ssl_expires_at=ssl_expires_at,
                )
        return _Attempt(
            success=True,
            status_code=status_code,
            latency_ms=latency_ms,
            ssl_expires_at=ssl_expires_at,
        )


def _elapsed_ms(started: float) -> float:
    return round((time.perf_counter() - started) * 1000, 2)
