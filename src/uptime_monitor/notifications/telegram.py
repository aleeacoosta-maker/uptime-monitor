"""Telegram Bot API notifier (``sendMessage`` with HTML parse mode)."""

from html import escape

import httpx
from pydantic import SecretStr

from uptime_monitor.domain.models import Alert
from uptime_monitor.notifications.base import Notifier, post_json
from uptime_monitor.notifications.formatting import AlertMessage, build_message

TELEGRAM_API_BASE = "https://api.telegram.org"
_MESSAGE_LIMIT = 4096


def render_telegram_html(message: AlertMessage) -> str:
    """Render with Telegram's HTML subset; every dynamic value is escaped."""
    lines = [f"<b>{escape(message.title, quote=False)}</b>", escape(message.summary, quote=False)]
    lines.append("")
    lines.extend(
        f"<b>{escape(field.name, quote=False)}:</b> {escape(field.value, quote=False)}"
        for field in message.fields
    )
    return "\n".join(lines)[:_MESSAGE_LIMIT]


class TelegramNotifier(Notifier):
    name = "telegram"

    def __init__(
        self,
        client: httpx.AsyncClient,
        bot_token: SecretStr,
        chat_id: str,
        *,
        timeout_seconds: float = 10.0,
    ) -> None:
        self._client = client
        self._bot_token = bot_token
        self._chat_id = chat_id
        self._timeout_seconds = timeout_seconds

    async def send(self, alert: Alert) -> None:
        url = f"{TELEGRAM_API_BASE}/bot{self._bot_token.get_secret_value()}/sendMessage"
        payload = {
            "chat_id": self._chat_id,
            "text": render_telegram_html(build_message(alert)),
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        await post_json(
            self._client, url, payload, channel=self.name, timeout_seconds=self._timeout_seconds
        )
