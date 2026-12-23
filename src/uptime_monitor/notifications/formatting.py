"""Channel-agnostic alert rendering: every notifier turns an :class:`AlertMessage` into its
own format (Discord embed, Telegram HTML, e-mail)."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from uptime_monitor.domain.models import Alert, AlertKind

COLOR_DOWN = 0xE5484D
COLOR_RECOVERED = 0x30A46C
COLOR_SSL_EXPIRING = 0xF5A524

EMPTY = "—"


@dataclass(frozen=True, slots=True)
class MessageField:
    name: str
    value: str
    inline: bool = True


@dataclass(frozen=True, slots=True)
class AlertMessage:
    title: str
    summary: str
    color: int
    fields: tuple[MessageField, ...]
    occurred_at: datetime


def format_duration(delta: timedelta) -> str:
    """``timedelta(hours=1, seconds=5)`` -> ``"1h 0m 5s"``."""
    total = max(int(delta.total_seconds()), 0)
    days, remainder = divmod(total, 86_400)
    hours, remainder = divmod(remainder, 3_600)
    minutes, seconds = divmod(remainder, 60)
    if days:
        return f"{days}d {hours}h {minutes}m {seconds}s"
    if hours:
        return f"{hours}h {minutes}m {seconds}s"
    if minutes:
        return f"{minutes}m {seconds}s"
    return f"{seconds}s"


def format_timestamp(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")


def format_latency(latency_ms: float | None) -> str:
    return EMPTY if latency_ms is None else f"{latency_ms:.0f} ms"


def _status_code(code: int | None) -> str:
    return EMPTY if code is None else str(code)


def build_message(alert: Alert) -> AlertMessage:
    url = MessageField("URL", alert.url, inline=False)
    match alert.kind:
        case AlertKind.DOWN:
            reason = alert.reason or "desconocido"
            return AlertMessage(
                title=f"🔴 {alert.service_name} está CAÍDO",
                summary=f"{alert.service_name} no responde correctamente.",
                color=COLOR_DOWN,
                fields=(
                    url,
                    MessageField("Motivo", reason, inline=False),
                    MessageField("Código HTTP", _status_code(alert.status_code)),
                    MessageField("Latencia", format_latency(alert.latency_ms)),
                    MessageField("Detectado", format_timestamp(alert.occurred_at)),
                ),
                occurred_at=alert.occurred_at,
            )
        case AlertKind.RECOVERED:
            duration = format_duration(alert.incident_duration or timedelta())
            return AlertMessage(
                title=f"🟢 {alert.service_name} se ha RECUPERADO",
                summary=f"{alert.service_name} vuelve a estar operativo tras {duration} caído.",
                color=COLOR_RECOVERED,
                fields=(
                    url,
                    MessageField("Duración de la caída", duration),
                    MessageField("Código HTTP", _status_code(alert.status_code)),
                    MessageField("Latencia", format_latency(alert.latency_ms)),
                    MessageField("Recuperado", format_timestamp(alert.occurred_at)),
                ),
                occurred_at=alert.occurred_at,
            )
        case AlertKind.SSL_EXPIRING:
            days = alert.ssl_days_left
            if days is not None and days < 0:
                summary = f"El certificado SSL de {alert.service_name} ha expirado."
            else:
                summary = f"El certificado SSL de {alert.service_name} expira en {days} días."
            expires = (
                EMPTY if alert.ssl_expires_at is None else format_timestamp(alert.ssl_expires_at)
            )
            return AlertMessage(
                title=f"🟠 Certificado SSL de {alert.service_name} próximo a expirar",
                summary=summary,
                color=COLOR_SSL_EXPIRING,
                fields=(
                    url,
                    MessageField("Expira", expires),
                    MessageField("Días restantes", EMPTY if days is None else str(days)),
                ),
                occurred_at=alert.occurred_at,
            )
        case _:
            return _host_message(alert)


def _host_message(alert: Alert) -> AlertMessage:
    """Alerts about a host's resources (``service_name`` is the host)."""
    host = alert.service_name
    glances = MessageField("Glances", alert.url, inline=False)
    duration = format_duration(alert.incident_duration or timedelta())
    when = format_timestamp(alert.occurred_at)
    reason = alert.reason or EMPTY
    match alert.kind:
        case AlertKind.HOST_DOWN:
            return AlertMessage(
                title=f"🔴 {host} no responde",
                summary=f"No se pueden leer los datos de {host}.",
                color=COLOR_DOWN,
                fields=(
                    glances,
                    MessageField("Motivo", reason, inline=False),
                    MessageField("Detectado", when),
                ),
                occurred_at=alert.occurred_at,
            )
        case AlertKind.HOST_RECOVERED:
            return AlertMessage(
                title=f"🟢 {host} vuelve a responder",
                summary=f"{host} vuelve a enviar datos tras {duration} sin respuesta.",
                color=COLOR_RECOVERED,
                fields=(
                    glances,
                    MessageField("Tiempo sin respuesta", duration),
                    MessageField("Recuperado", when),
                ),
                occurred_at=alert.occurred_at,
            )
        case AlertKind.HOST_LIMIT:
            return AlertMessage(
                title=f"🟠 {host}: {reason}",
                summary=f"{host}: {reason}.",
                color=COLOR_SSL_EXPIRING,
                fields=(glances, MessageField("Detectado", when)),
                occurred_at=alert.occurred_at,
            )
        case _:
            return AlertMessage(
                title=f"🟢 {host}: {reason}",
                summary=f"{host}: {reason} tras {duration} por encima del límite.",
                color=COLOR_RECOVERED,
                fields=(
                    glances,
                    MessageField("Duración", duration),
                    MessageField("Normalizado", when),
                ),
                occurred_at=alert.occurred_at,
            )
