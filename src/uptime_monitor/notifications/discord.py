"""Discord webhook notifier with rich embeds colored by alert kind."""

import httpx
from pydantic import SecretStr

from uptime_monitor.domain.models import Alert
from uptime_monitor.notifications.base import Notifier, post_json
from uptime_monitor.notifications.formatting import EMPTY, build_message

# Discord embed limits: https://discord.com/developers/docs/resources/message#embed-object-embed-limits
_TITLE_LIMIT = 256
_DESCRIPTION_LIMIT = 4096
_FIELD_NAME_LIMIT = 256
_FIELD_VALUE_LIMIT = 1024


def build_discord_payload(alert: Alert, username: str = "Uptime Monitor") -> dict[str, object]:
    message = build_message(alert)
    return {
        "username": username,
        # Never ping @everyone/@here/roles, whatever text ends up in the alert.
        "allowed_mentions": {"parse": []},
        "embeds": [
            {
                "title": message.title[:_TITLE_LIMIT],
                "description": message.summary[:_DESCRIPTION_LIMIT],
                "color": message.color,
                "fields": [
                    {
                        "name": field.name[:_FIELD_NAME_LIMIT],
                        "value": (field.value or EMPTY)[:_FIELD_VALUE_LIMIT],
                        "inline": field.inline,
                    }
                    for field in message.fields
                ],
                "timestamp": message.occurred_at.isoformat(),
                "footer": {"text": "uptime-monitor"},
            }
        ],
    }


class DiscordNotifier(Notifier):
    name = "discord"

    def __init__(
        self, client: httpx.AsyncClient, webhook_url: SecretStr, *, timeout_seconds: float = 10.0
    ) -> None:
        self._client = client
        self._webhook_url = webhook_url
        self._timeout_seconds = timeout_seconds

    async def send(self, alert: Alert) -> None:
        await post_json(
            self._client,
            self._webhook_url.get_secret_value(),
            build_discord_payload(alert),
            channel=self.name,
            timeout_seconds=self._timeout_seconds,
        )
