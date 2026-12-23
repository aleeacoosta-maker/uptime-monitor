"""The :class:`Notifier` strategy interface and shared HTTP helper."""

from abc import ABC, abstractmethod
from collections.abc import Mapping
from typing import ClassVar

import httpx

from uptime_monitor.domain.models import Alert

MAX_ERROR_BODY = 200


class NotificationError(Exception):
    """A channel failed to deliver an alert. Messages never contain secrets."""


class Notifier(ABC):
    """A notification channel (Strategy pattern)."""

    name: ClassVar[str]

    @abstractmethod
    async def send(self, alert: Alert) -> None:
        """Deliver ``alert`` or raise :class:`NotificationError`."""


async def post_json(
    client: httpx.AsyncClient,
    url: str,
    payload: Mapping[str, object],
    *,
    channel: str,
    timeout_seconds: float,
) -> None:
    """POST ``payload`` as JSON. ``url`` is treated as a secret and redacted from errors."""
    try:
        response = await client.post(url, json=payload, timeout=httpx.Timeout(timeout_seconds))
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        detail = str(exc).replace(url, "<redacted>")
        # ``from None``: the original traceback may carry the URL (and its token).
        raise NotificationError(f"{channel}: {type(exc).__name__}: {detail}") from None
    if response.is_error:
        body = response.text[:MAX_ERROR_BODY].replace(url, "<redacted>")
        raise NotificationError(f"{channel}: HTTP {response.status_code}: {body}")
