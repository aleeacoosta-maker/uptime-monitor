"""Factory for outgoing HTTP clients: every request gets explicit headers and timeouts."""

import httpx

DEFAULT_TIMEOUT_SECONDS = 10.0


def create_http_client(
    user_agent: str,
    *,
    max_connections: int = 20,
    keepalive: bool = True,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
) -> httpx.AsyncClient:
    """Build an :class:`httpx.AsyncClient` with safe defaults.

    ``keepalive=False`` forces a fresh connection per request, which is what an uptime check
    wants: DNS, TCP and TLS are exercised (and measured) every time.
    """
    return httpx.AsyncClient(
        headers={"User-Agent": user_agent, "Accept": "*/*", "Cache-Control": "no-cache"},
        timeout=httpx.Timeout(timeout_seconds),
        limits=httpx.Limits(
            max_connections=max_connections,
            max_keepalive_connections=max_connections if keepalive else 0,
        ),
        follow_redirects=False,
    )
