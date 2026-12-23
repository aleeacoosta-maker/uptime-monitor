"""Configuration loading.

* ``config.yaml``: *what* to monitor (services, check policy). Validated by :class:`AppConfig`.
* Environment / ``.env``: *how* to run and every secret. Validated by :class:`Settings`.

Secrets never live in ``config.yaml`` and are stored as :class:`pydantic.SecretStr`, so they
are masked in ``repr()`` and never echoed back in validation errors.
"""

import os
import re
from collections import Counter
from pathlib import Path
from typing import Any, Literal, Self

import yaml
from dotenv import dotenv_values
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    SecretStr,
    ValidationError,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

from uptime_monitor import __version__
from uptime_monitor.domain.hosts import HostConfig
from uptime_monitor.domain.models import CheckPolicy, ServiceConfig

ENV_FILE = Path(".env")
TELEGRAM_CHAT_ID_PATTERN = re.compile(r"^(-?\d+|@[A-Za-z0-9_]{5,})$")
# PhoneBox accepts keys of 1-64 letters, digits, '.', '_' or '-'; a leading alphanumeric
# additionally rules out path segments such as "..".
PHONEBOX_KEY_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_.\-]{0,63}$"


class ConfigError(Exception):
    """The configuration cannot be loaded or is invalid."""


class MonitorSettings(BaseModel):
    """Global behaviour of the monitor."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    concurrency: int = Field(default=10, ge=1, le=200)
    retention_days: int = Field(default=90, ge=1, le=3650)
    # Host samples are frequent (one every 30 s by default): they are kept for less time.
    host_retention_days: int = Field(default=7, ge=1, le=365)
    ssl_alert_cooldown_hours: float = Field(default=24, gt=0, le=720)
    user_agent: str = Field(default=f"uptime-monitor/{__version__}", min_length=1, max_length=256)


class AppConfig(BaseModel):
    """Content of ``config.yaml``."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    monitor: MonitorSettings = Field(default_factory=MonitorSettings)
    defaults: CheckPolicy = Field(default_factory=CheckPolicy)
    # May be empty: services can be added later from the dashboard.
    services: tuple[ServiceConfig, ...] = ()
    # Machines whose CPU, RAM, disks and temperature are read from Glances.
    hosts: tuple[HostConfig, ...] = ()

    @model_validator(mode="before")
    @classmethod
    def _apply_defaults(cls, data: Any) -> Any:
        """Merge ``defaults`` into every service; keys set on the service win."""
        if not isinstance(data, dict):
            return data
        for key in ("services", "hosts"):
            if key in data and data[key] is None:  # a bare "services:" key
                data = {**data, key: []}
        defaults = data.get("defaults") or {}
        services = data.get("services")
        if not isinstance(defaults, dict) or not isinstance(services, list):
            return data
        try:
            CheckPolicy.model_validate(defaults)
        except ValidationError:
            # Invalid defaults are reported once, under ``defaults.*``, not once per service.
            return {**data, "defaults": defaults}
        merged = [{**defaults, **svc} if isinstance(svc, dict) else svc for svc in services]
        return {**data, "defaults": defaults, "services": merged}

    @model_validator(mode="after")
    def _unique_names(self) -> Self:
        for kind, names in (
            ("service", [service.name for service in self.services]),
            ("host", [host.name for host in self.hosts]),
        ):
            counts = Counter(name.casefold() for name in names)
            duplicates = sorted(name for name, count in counts.items() if count > 1)
            if duplicates:
                raise ValueError(f"duplicate {kind} names: {', '.join(duplicates)}")
        return self


class Settings(BaseSettings):
    """Runtime settings and secrets, read from the environment and an optional ``.env``."""

    model_config = SettingsConfigDict(
        env_prefix="UPTIME_",
        env_file=ENV_FILE,
        env_file_encoding="utf-8",
        env_ignore_empty=True,
        extra="ignore",
        frozen=True,
    )

    config_path: Path = Path("config.yaml")
    db_path: Path = Path("data/uptime.db")
    api_host: str = "127.0.0.1"
    api_port: int = Field(default=8080, ge=1, le=65535)
    # Turns off adding/removing services from the dashboard (also refused unless the request
    # comes from this machine).
    api_read_only: bool = False
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = Field(
        default="INFO", validation_alias="LOG_LEVEL"
    )
    log_format: Literal["text", "json"] = Field(default="text", validation_alias="LOG_FORMAT")

    discord_webhook_url: SecretStr | None = Field(
        default=None, validation_alias="DISCORD_WEBHOOK_URL"
    )
    telegram_bot_token: SecretStr | None = Field(
        default=None, validation_alias="TELEGRAM_BOT_TOKEN"
    )
    telegram_chat_id: str | None = Field(default=None, validation_alias="TELEGRAM_CHAT_ID")

    smtp_host: str | None = Field(default=None, validation_alias="SMTP_HOST")
    smtp_port: int = Field(default=587, ge=1, le=65535, validation_alias="SMTP_PORT")
    smtp_security: Literal["starttls", "ssl"] = Field(
        default="starttls", validation_alias="SMTP_SECURITY"
    )
    smtp_username: str | None = Field(default=None, validation_alias="SMTP_USERNAME")
    smtp_password: SecretStr | None = Field(default=None, validation_alias="SMTP_PASSWORD")
    smtp_from: str | None = Field(default=None, validation_alias="SMTP_FROM")
    smtp_to: str | None = Field(default=None, validation_alias="SMTP_TO")
    smtp_timeout_seconds: float = Field(
        default=15, gt=0, le=120, validation_alias="SMTP_TIMEOUT_SECONDS"
    )

    phonebox_url: HttpUrl | None = Field(default=None, validation_alias="PHONEBOX_URL")
    phonebox_key: str = Field(
        default="uptime-monitor", pattern=PHONEBOX_KEY_PATTERN, validation_alias="PHONEBOX_KEY"
    )
    phonebox_interval_seconds: float = Field(
        default=15, ge=5, le=3600, validation_alias="PHONEBOX_INTERVAL_SECONDS"
    )

    @property
    def phonebox_push_url(self) -> str | None:
        """``POST`` target of the PhoneBox agent's push API, or ``None`` when disabled."""
        if self.phonebox_url is None:
            return None
        return f"{str(self.phonebox_url).rstrip('/')}/api/push/{self.phonebox_key}"

    @property
    def smtp_recipients(self) -> tuple[str, ...]:
        if not self.smtp_to:
            return ()
        return tuple(address.strip() for address in self.smtp_to.split(",") if address.strip())

    @property
    def enabled_channels(self) -> tuple[str, ...]:
        channels: list[str] = []
        if self.discord_webhook_url is not None:
            channels.append("discord")
        if self.telegram_bot_token is not None:
            channels.append("telegram")
        if self.smtp_host is not None:
            channels.append("email")
        return tuple(channels)

    @model_validator(mode="after")
    def _validate_channels(self) -> Self:
        webhook = self.discord_webhook_url
        if webhook is not None and not webhook.get_secret_value().startswith("https://"):
            raise ValueError("DISCORD_WEBHOOK_URL must be an https:// URL")
        if (self.telegram_bot_token is None) != (self.telegram_chat_id is None):
            raise ValueError("TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID must be set together")
        if self.telegram_chat_id is not None and not TELEGRAM_CHAT_ID_PATTERN.match(
            self.telegram_chat_id
        ):
            raise ValueError("TELEGRAM_CHAT_ID must be a numeric id or an @channel name")
        if self.smtp_host is not None:
            if not self.smtp_from or not self.smtp_recipients:
                raise ValueError("SMTP_FROM and SMTP_TO are required when SMTP_HOST is set")
            if (self.smtp_username is None) != (self.smtp_password is None):
                raise ValueError("SMTP_USERNAME and SMTP_PASSWORD must be set together")
        return self


def format_validation_error(exc: ValidationError, source: str) -> str:
    """Human readable summary of a validation error. Input values are never echoed."""
    lines = [f"{exc.error_count()} error(s) in {source}:"]
    for error in exc.errors(include_url=False, include_input=False):
        location = ".".join(str(part) for part in error["loc"]) or "<root>"
        lines.append(f"  - {location}: {error['msg']}")
    return "\n".join(lines)


def read_secret(name: str, env_file: Path = ENV_FILE) -> SecretStr | None:
    """Value of a secret named in ``config.yaml`` (e.g. ``password_env``).

    Looked up like :class:`Settings` does: the environment first, then ``.env``.
    """
    value = os.environ.get(name)
    if value is None and env_file.is_file():
        value = dotenv_values(env_file, encoding="utf-8").get(name)
    return SecretStr(value) if value else None


def missing_secrets(config: AppConfig, env_file: Path = ENV_FILE) -> list[str]:
    """Names of the ``password_env`` variables used in ``config.yaml`` that are not set."""
    names = {host.password_env for host in config.hosts if host.password_env is not None}
    return sorted(name for name in names if read_secret(name, env_file) is None)


def load_settings(**overrides: Any) -> Settings:
    """Build :class:`Settings`; explicit ``overrides`` (e.g. CLI flags) beat the environment."""
    try:
        return Settings(**overrides)
    except ValidationError as exc:
        raise ConfigError(format_validation_error(exc, "environment/.env")) from None


def parse_config_text(text: str, source: str) -> dict[str, Any]:
    """Parse the YAML of a ``config.yaml`` into its top-level mapping (not validated yet)."""
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ConfigError(f"Invalid YAML in {source}: {exc}") from None
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError(f"{source} must contain a YAML mapping with a 'services' list")
    return data


def validate_config(data: dict[str, Any], source: str) -> AppConfig:
    try:
        return AppConfig.model_validate(data)
    except ValidationError as exc:
        raise ConfigError(format_validation_error(exc, source)) from None


def load_config(path: Path) -> AppConfig:
    """Read and validate ``config.yaml``."""
    try:
        text = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        raise ConfigError(f"Config file not found: {path}") from None
    except OSError as exc:
        raise ConfigError(f"Cannot read config file {path}: {exc}") from None
    return validate_config(parse_config_text(text, str(path)), str(path))
