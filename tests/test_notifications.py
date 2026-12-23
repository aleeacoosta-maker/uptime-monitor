"""Notification channels (respx for HTTP, a fake SMTP server for e-mail) and the dispatcher."""

import asyncio
import json
import logging
import smtplib
import ssl
from datetime import timedelta
from email.message import EmailMessage
from typing import Any, ClassVar, Self

import httpx
import pytest
import respx
from pydantic import SecretStr

from tests.factories import RecordingNotifier, make_alert
from uptime_monitor.config import Settings
from uptime_monitor.domain.models import Alert, AlertKind
from uptime_monitor.notifications.base import NotificationError, Notifier
from uptime_monitor.notifications.discord import DiscordNotifier
from uptime_monitor.notifications.dispatcher import NotificationDispatcher, build_notifiers
from uptime_monitor.notifications.email import EmailNotifier, SmtpConfig
from uptime_monitor.notifications.formatting import (
    COLOR_DOWN,
    COLOR_RECOVERED,
    COLOR_SSL_EXPIRING,
    build_message,
    format_duration,
)
from uptime_monitor.notifications.telegram import TelegramNotifier

WEBHOOK = "https://discord.com/api/webhooks/123/super-secret-token"
BOT_TOKEN = "123456:ABC-very-secret"
TELEGRAM_URL = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"


def embed_fields(payload: dict[str, Any]) -> dict[str, str]:
    return {field["name"]: field["value"] for field in payload["embeds"][0]["fields"]}


# ------------------------------------------------------------------ formatting


@pytest.mark.parametrize(
    ("delta", "expected"),
    [
        (timedelta(seconds=0), "0s"),
        (timedelta(seconds=42), "42s"),
        (timedelta(minutes=5, seconds=3), "5m 3s"),
        (timedelta(hours=1, seconds=5), "1h 0m 5s"),
        (timedelta(days=2, hours=3, minutes=4, seconds=5), "2d 3h 4m 5s"),
        (timedelta(seconds=-5), "0s"),
    ],
)
def test_format_duration(delta: timedelta, expected: str) -> None:
    assert format_duration(delta) == expected


def test_expired_certificate_message() -> None:
    message = build_message(make_alert(AlertKind.SSL_EXPIRING, ssl_days_left=-2))

    assert message.summary == "El certificado SSL de api ha expirado."


# ------------------------------------------------------------------ Discord


async def test_discord_down_embed(respx_mock: respx.MockRouter, client: httpx.AsyncClient) -> None:
    route = respx_mock.post(WEBHOOK).respond(204)

    await DiscordNotifier(client, SecretStr(WEBHOOK)).send(make_alert(AlertKind.DOWN))

    payload = json.loads(route.calls.last.request.content)
    embed = payload["embeds"][0]
    assert embed["color"] == COLOR_DOWN
    assert embed["title"] == "🔴 api está CAÍDO"
    assert embed["timestamp"] == "2026-01-01T12:00:00+00:00"
    assert embed_fields(payload) == {
        "URL": "https://api.example.com/health",
        "Motivo": "HTTP 503 inesperado (esperado: 200)",
        "Código HTTP": "503",
        "Latencia": "123 ms",
        "Detectado": "2026-01-01 12:00:00 UTC",
    }
    assert payload["allowed_mentions"] == {"parse": []}


async def test_discord_recovered_and_ssl_colors(
    respx_mock: respx.MockRouter, client: httpx.AsyncClient
) -> None:
    route = respx_mock.post(WEBHOOK).respond(204)
    notifier = DiscordNotifier(client, SecretStr(WEBHOOK))

    await notifier.send(make_alert(AlertKind.RECOVERED))
    recovered = json.loads(route.calls[0].request.content)
    await notifier.send(make_alert(AlertKind.SSL_EXPIRING))
    expiring = json.loads(route.calls[1].request.content)

    assert recovered["embeds"][0]["color"] == COLOR_RECOVERED
    assert embed_fields(recovered)["Duración de la caída"] == "5m 3s"
    assert expiring["embeds"][0]["color"] == COLOR_SSL_EXPIRING
    assert embed_fields(expiring)["Días restantes"] == "7"


async def test_discord_http_error_never_leaks_the_webhook(
    respx_mock: respx.MockRouter, client: httpx.AsyncClient
) -> None:
    respx_mock.post(WEBHOOK).respond(500, text=f"upstream failed for {WEBHOOK}")

    with pytest.raises(NotificationError) as excinfo:
        await DiscordNotifier(client, SecretStr(WEBHOOK)).send(make_alert())

    assert "HTTP 500" in str(excinfo.value)
    assert "super-secret-token" not in str(excinfo.value)


async def test_discord_network_error_never_leaks_the_webhook(
    respx_mock: respx.MockRouter, client: httpx.AsyncClient
) -> None:
    respx_mock.post(WEBHOOK).mock(side_effect=httpx.ConnectError(f"cannot connect to {WEBHOOK}"))

    with pytest.raises(NotificationError) as excinfo:
        await DiscordNotifier(client, SecretStr(WEBHOOK)).send(make_alert())

    assert "ConnectError" in str(excinfo.value)
    assert "super-secret-token" not in str(excinfo.value)
    assert excinfo.value.__cause__ is None


# ------------------------------------------------------------------ Telegram


async def test_telegram_sends_escaped_html(
    respx_mock: respx.MockRouter, client: httpx.AsyncClient
) -> None:
    route = respx_mock.post(TELEGRAM_URL).respond(200, json={"ok": True})
    alert = make_alert(reason="<script>alert(1)</script> & co")

    await TelegramNotifier(client, SecretStr(BOT_TOKEN), "-100123").send(alert)

    payload = json.loads(route.calls.last.request.content)
    assert payload["chat_id"] == "-100123"
    assert payload["parse_mode"] == "HTML"
    assert payload["disable_web_page_preview"] is True
    assert payload["text"].startswith("<b>🔴 api está CAÍDO</b>")
    assert "<b>Motivo:</b> &lt;script&gt;alert(1)&lt;/script&gt; &amp; co" in payload["text"]


async def test_telegram_error_never_leaks_the_token(
    respx_mock: respx.MockRouter, client: httpx.AsyncClient
) -> None:
    respx_mock.post(TELEGRAM_URL).respond(
        400, json={"ok": False, "description": "Bad Request: chat not found"}
    )

    with pytest.raises(NotificationError) as excinfo:
        await TelegramNotifier(client, SecretStr(BOT_TOKEN), "42").send(make_alert())

    assert "chat not found" in str(excinfo.value)
    assert BOT_TOKEN not in str(excinfo.value)


# ------------------------------------------------------------------ e-mail


class FakeSMTP:
    instances: ClassVar[list["FakeSMTP"]] = []
    fail_login: ClassVar[bool] = False

    def __init__(self, host: str, port: int, timeout: float) -> None:
        self.address = (host, port)
        self.timeout = timeout
        self.tls_context: ssl.SSLContext | None = None
        self.credentials: tuple[str, str] | None = None
        self.sent: list[EmailMessage] = []
        FakeSMTP.instances.append(self)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def starttls(self, context: ssl.SSLContext) -> None:
        self.tls_context = context

    def login(self, user: str, password: str) -> None:
        if FakeSMTP.fail_login:
            raise smtplib.SMTPAuthenticationError(535, b"Authentication failed")
        self.credentials = (user, password)

    def send_message(self, message: EmailMessage) -> None:
        self.sent.append(message)


@pytest.fixture
def fake_smtp(monkeypatch: pytest.MonkeyPatch) -> type[FakeSMTP]:
    FakeSMTP.instances = []
    FakeSMTP.fail_login = False
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    return FakeSMTP


SMTP_CONFIG = SmtpConfig(
    host="smtp.example.com",
    port=587,
    security="starttls",
    sender="Uptime <alerts@example.com>",
    recipients=("ops@example.com", "dev@example.com"),
    username="alerts@example.com",
    password=SecretStr("app-password"),
)


async def test_email_uses_starttls_login_and_multipart(fake_smtp: type[FakeSMTP]) -> None:
    await EmailNotifier(SMTP_CONFIG).send(make_alert(AlertKind.RECOVERED))

    (smtp,) = fake_smtp.instances
    assert smtp.address == ("smtp.example.com", 587)
    assert smtp.tls_context is not None
    assert smtp.credentials == ("alerts@example.com", "app-password")
    (message,) = smtp.sent
    assert message["Subject"] == "🟢 api se ha RECUPERADO"
    assert message["To"] == "ops@example.com, dev@example.com"
    plain = message.get_body(preferencelist=("plain",))
    html = message.get_body(preferencelist=("html",))
    assert plain is not None
    assert "Duración de la caída: 5m 3s" in plain.get_content()
    assert html is not None
    assert "<table>" in html.get_content()


async def test_email_failure_is_reported_without_password(fake_smtp: type[FakeSMTP]) -> None:
    fake_smtp.fail_login = True

    with pytest.raises(NotificationError) as excinfo:
        await EmailNotifier(SMTP_CONFIG).send(make_alert())

    assert "SMTPAuthenticationError" in str(excinfo.value)
    assert "app-password" not in str(excinfo.value)


# ------------------------------------------------------------------ dispatcher


class FailingNotifier(Notifier):
    name = "failing"

    async def send(self, alert: Alert) -> None:
        raise NotificationError("failing: HTTP 500")


class CrashingNotifier(Notifier):
    name = "crashing"

    async def send(self, alert: Alert) -> None:
        raise RuntimeError("bug")


class HangingNotifier(Notifier):
    name = "hanging"

    async def send(self, alert: Alert) -> None:
        await asyncio.sleep(30)


async def test_dispatcher_isolates_failing_channels(caplog: pytest.LogCaptureFixture) -> None:
    healthy = RecordingNotifier()
    dispatcher = NotificationDispatcher([FailingNotifier(), CrashingNotifier(), healthy])
    alert = make_alert()

    with caplog.at_level(logging.INFO):
        outcome = await dispatcher.dispatch(alert)

    assert outcome == {"failing": False, "crashing": False, "recording": True}
    assert healthy.sent == [alert]
    assert "Notification failed" in caplog.text
    assert "Unexpected error while sending notification" in caplog.text


async def test_dispatcher_times_out_hanging_channels() -> None:
    healthy = RecordingNotifier()
    dispatcher = NotificationDispatcher([HangingNotifier(), healthy], channel_timeout_seconds=0.05)

    outcome = await dispatcher.dispatch(make_alert())

    assert outcome == {"hanging": False, "recording": True}


async def test_dispatcher_sends_in_parallel() -> None:
    first_started = asyncio.Event()

    class Waiter(Notifier):
        name = "waiter"

        async def send(self, alert: Alert) -> None:
            await first_started.wait()  # deadlocks (and times out) if sends were sequential

    class Starter(Notifier):
        name = "starter"

        async def send(self, alert: Alert) -> None:
            first_started.set()

    dispatcher = NotificationDispatcher([Waiter(), Starter()], channel_timeout_seconds=1)

    assert await dispatcher.dispatch(make_alert()) == {"waiter": True, "starter": True}


async def test_dispatcher_without_channels_is_a_noop() -> None:
    assert await NotificationDispatcher([]).dispatch(make_alert()) == {}


async def test_build_notifiers_from_settings(
    monkeypatch: pytest.MonkeyPatch, client: httpx.AsyncClient
) -> None:
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", WEBHOOK)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", BOT_TOKEN)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    monkeypatch.setenv("SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("SMTP_FROM", "alerts@example.com")
    monkeypatch.setenv("SMTP_TO", "ops@example.com")

    notifiers = build_notifiers(Settings(), client)

    assert [notifier.name for notifier in notifiers] == ["discord", "telegram", "email"]


async def test_no_channels_without_credentials(client: httpx.AsyncClient) -> None:
    assert build_notifiers(Settings(), client) == []
