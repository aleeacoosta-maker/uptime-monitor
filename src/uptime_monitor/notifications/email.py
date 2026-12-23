"""SMTP e-mail notifier with mandatory TLS (STARTTLS or implicit SSL).

:mod:`smtplib` is blocking, so delivery runs in a worker thread.
"""

import asyncio
import smtplib
import ssl
from dataclasses import dataclass
from email.message import EmailMessage
from html import escape
from typing import Literal

from pydantic import SecretStr

from uptime_monitor.domain.models import Alert
from uptime_monitor.notifications.base import NotificationError, Notifier
from uptime_monitor.notifications.formatting import AlertMessage, build_message


@dataclass(frozen=True, slots=True)
class SmtpConfig:
    host: str
    port: int
    security: Literal["starttls", "ssl"]
    sender: str
    recipients: tuple[str, ...]
    username: str | None = None
    password: SecretStr | None = None
    timeout_seconds: float = 15.0


def build_email(message: AlertMessage, sender: str, recipients: tuple[str, ...]) -> EmailMessage:
    email = EmailMessage()
    email["Subject"] = message.title
    email["From"] = sender
    email["To"] = ", ".join(recipients)

    text_lines = [message.summary, ""]
    text_lines.extend(f"{field.name}: {field.value}" for field in message.fields)
    email.set_content("\n".join(text_lines))

    color = f"#{message.color:06x}"
    rows = "".join(
        f"<tr><th align='left' style='padding:4px 12px 4px 0'>{escape(field.name)}</th>"
        f"<td style='padding:4px 0'>{escape(field.value)}</td></tr>"
        for field in message.fields
    )
    html = (
        f"<div style='font-family:system-ui,sans-serif;border-left:4px solid {color};"
        f"padding:8px 16px'><h2 style='margin:0 0 8px'>{escape(message.title)}</h2>"
        f"<p>{escape(message.summary)}</p><table>{rows}</table>"
        "<p style='color:#888;font-size:12px'>uptime-monitor</p></div>"
    )
    email.add_alternative(html, subtype="html")
    return email


class EmailNotifier(Notifier):
    name = "email"

    def __init__(self, config: SmtpConfig) -> None:
        self._config = config

    async def send(self, alert: Alert) -> None:
        email = build_email(build_message(alert), self._config.sender, self._config.recipients)
        await asyncio.to_thread(self._deliver, email)

    def _deliver(self, email: EmailMessage) -> None:
        config = self._config
        context = ssl.create_default_context()
        try:
            if config.security == "ssl":
                smtp: smtplib.SMTP = smtplib.SMTP_SSL(
                    config.host, config.port, timeout=config.timeout_seconds, context=context
                )
            else:
                smtp = smtplib.SMTP(config.host, config.port, timeout=config.timeout_seconds)
            with smtp:
                if config.security == "starttls":
                    smtp.starttls(context=context)
                if config.username is not None and config.password is not None:
                    smtp.login(config.username, config.password.get_secret_value())
                smtp.send_message(email)
        except (smtplib.SMTPException, OSError) as exc:
            raise NotificationError(f"email: {type(exc).__name__}: {exc}") from None
