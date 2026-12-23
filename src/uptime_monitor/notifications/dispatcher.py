"""Fan-out of alerts to every enabled channel, in parallel and failure-isolated."""

import asyncio
import logging
from collections.abc import Sequence

import httpx

from uptime_monitor.config import Settings
from uptime_monitor.domain.models import Alert
from uptime_monitor.notifications.base import NotificationError, Notifier
from uptime_monitor.notifications.discord import DiscordNotifier
from uptime_monitor.notifications.email import EmailNotifier, SmtpConfig
from uptime_monitor.notifications.telegram import TelegramNotifier

logger = logging.getLogger(__name__)

DEFAULT_CHANNEL_TIMEOUT_SECONDS = 30.0


class NotificationDispatcher:
    """Sends an alert to all notifiers concurrently.

    A failing (or hanging) channel is logged and reported as ``False``; it never prevents the
    other channels from delivering, nor propagates to the monitor loop.
    """

    def __init__(
        self,
        notifiers: Sequence[Notifier],
        *,
        channel_timeout_seconds: float = DEFAULT_CHANNEL_TIMEOUT_SECONDS,
    ) -> None:
        self._notifiers = tuple(notifiers)
        self._timeout = channel_timeout_seconds

    @property
    def channels(self) -> tuple[str, ...]:
        return tuple(notifier.name for notifier in self._notifiers)

    async def dispatch(self, alert: Alert) -> dict[str, bool]:
        """Deliver ``alert`` everywhere. Returns ``{channel: delivered}``."""
        outcomes = await asyncio.gather(
            *(self._deliver(notifier, alert) for notifier in self._notifiers)
        )
        return dict(zip(self.channels, outcomes, strict=True))

    async def _deliver(self, notifier: Notifier, alert: Alert) -> bool:
        context = {"channel": notifier.name, "service": alert.service_name, "alert": alert.kind}
        try:
            async with asyncio.timeout(self._timeout):
                await notifier.send(alert)
        except NotificationError as exc:
            # Logged without traceback on purpose: the message is already sanitized.
            logger.error("Notification failed", extra={**context, "error": str(exc)})
            return False
        except TimeoutError:
            logger.error("Notification timed out", extra={**context, "timeout_s": self._timeout})
            return False
        except Exception:
            logger.exception("Unexpected error while sending notification", extra=context)
            return False
        logger.info("Notification sent", extra=context)
        return True


def build_notifiers(settings: Settings, client: httpx.AsyncClient) -> list[Notifier]:
    """Instantiate one notifier per channel whose credentials are configured."""
    notifiers: list[Notifier] = []
    if settings.discord_webhook_url is not None:
        notifiers.append(DiscordNotifier(client, settings.discord_webhook_url))
    if settings.telegram_bot_token is not None and settings.telegram_chat_id is not None:
        notifiers.append(
            TelegramNotifier(client, settings.telegram_bot_token, settings.telegram_chat_id)
        )
    if settings.smtp_host is not None and settings.smtp_from is not None:
        notifiers.append(
            EmailNotifier(
                SmtpConfig(
                    host=settings.smtp_host,
                    port=settings.smtp_port,
                    security=settings.smtp_security,
                    sender=settings.smtp_from,
                    recipients=settings.smtp_recipients,
                    username=settings.smtp_username,
                    password=settings.smtp_password,
                    timeout_seconds=settings.smtp_timeout_seconds,
                )
            )
        )
    return notifiers
