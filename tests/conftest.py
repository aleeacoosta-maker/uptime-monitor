import logging
import os
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import httpx
import pytest

from uptime_monitor.http_client import create_http_client
from uptime_monitor.storage.repository import SQLiteRepository

_ENV_PREFIXES = ("UPTIME_", "DISCORD_", "TELEGRAM_", "SMTP_", "LOG_", "PHONEBOX_")


@pytest.fixture(autouse=True)
def _isolated_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Tests never see the developer's environment variables or ``.env`` file."""
    for name in list(os.environ):
        if name.startswith(_ENV_PREFIXES):
            monkeypatch.delenv(name)
    monkeypatch.chdir(tmp_path)


@pytest.fixture(autouse=True)
def _restore_root_logger() -> Iterator[None]:
    """The CLI configures the root logger; undo it so tests stay independent."""
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    yield
    root.handlers[:] = handlers
    root.setLevel(level)


@pytest.fixture
def repository() -> Iterator[SQLiteRepository]:
    repo = SQLiteRepository(":memory:")
    yield repo
    repo.close()


@pytest.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    async with create_http_client("uptime-monitor-tests") as http_client:
        yield http_client
