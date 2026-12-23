"""uvicorn embedded in the monitor's event loop.

* Signal handling stays with the monitor (one graceful shutdown path for everything).
* The listening socket is bound *before* the server starts, so "address already in use" surfaces
  as a regular :class:`OSError` instead of uvicorn calling ``sys.exit()`` mid-flight.
"""

import contextlib
import socket
import sys
from collections.abc import Generator

import uvicorn
from fastapi import FastAPI


class EmbeddedServer(uvicorn.Server):
    """A uvicorn server that never installs signal handlers; stop it with ``should_exit``."""

    @contextlib.contextmanager
    def capture_signals(self) -> Generator[None]:
        yield


def bind_socket(host: str, port: int) -> socket.socket:
    """Create a listening-ready TCP socket bound to ``host:port`` (IPv4 or IPv6)."""
    family, kind, proto, _, address = socket.getaddrinfo(
        host, port, type=socket.SOCK_STREAM, flags=socket.AI_PASSIVE
    )[0]
    sock = socket.socket(family, kind, proto)
    try:
        if sys.platform != "win32":
            # On Windows SO_REUSEADDR would allow two processes on the same port.
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(address)
    except OSError:
        sock.close()
        raise
    return sock


def create_server(app: FastAPI) -> EmbeddedServer:
    config = uvicorn.Config(
        app,
        lifespan="off",
        log_config=None,  # inherit the process-wide logging configuration
        access_log=False,  # the dashboard polls every few seconds; keep logs useful
        server_header=False,
        timeout_graceful_shutdown=5,
    )
    return EmbeddedServer(config)
