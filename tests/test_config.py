"""Configuration loading and validation (config.yaml + environment/.env)."""

from pathlib import Path

import pytest

from tests.factories import PROJECT_ROOT
from uptime_monitor.config import ConfigError, load_config, load_settings


def write_config(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_example_config_is_valid() -> None:
    config = load_config(PROJECT_ROOT / "config.example.yaml")

    services = {service.name: service for service in config.services}
    assert list(services) == ["example", "github", "httpbin-api"]
    assert services["example"].keyword == "Example Domain"
    assert services["github"].method == "HEAD"
    assert services["github"].interval_seconds == 120
    assert services["httpbin-api"].expected_status == (200, 204)
    assert services["httpbin-api"].failure_threshold == 2


def test_defaults_are_inherited_and_overridable(tmp_path: Path) -> None:
    path = write_config(
        tmp_path,
        """
defaults:
  timeout_seconds: 3
  retries: 4
services:
  - name: a
    url: https://a.example.com
  - name: b
    url: https://b.example.com
    retries: 0
""",
    )

    a, b = load_config(path).services

    assert (a.timeout_seconds, a.retries) == (3, 4)
    assert (b.timeout_seconds, b.retries) == (3, 0)


def test_invalid_defaults_are_reported_once(tmp_path: Path) -> None:
    path = write_config(
        tmp_path,
        """
defaults:
  timeout_seconds: -1
services:
  - {name: a, url: "https://a.example.com"}
  - {name: b, url: "https://b.example.com"}
""",
    )

    with pytest.raises(ConfigError) as excinfo:
        load_config(path)

    message = str(excinfo.value)
    assert "1 error(s)" in message
    assert "defaults.timeout_seconds" in message


@pytest.mark.parametrize(
    ("services", "expected"),
    [
        ('[{name: a, url: "not a url"}]', "services.0.url"),
        ('[{name: a, url: "ftp://a.example.com"}]', "services.0.url"),
        ('[{name: a, url: "https://a.example.com", method: HEAD, keyword: x}]', "keyword"),
        ('[{name: a, url: "https://a.example.com", expected_status: [999]}]', "expected_status"),
        ('[{name: a, url: "https://a.example.com", interval_seconds: 1}]', "interval_seconds"),
        ('[{name: a, url: "https://a.example.com", unknown: 1}]', "unknown"),
        ('[{name: "bad/name", url: "https://a.example.com"}]', "services.0.name"),
        (
            '[{name: API, url: "https://a.example.com"}, {name: api, url: "https://b.example.com"}]',
            "duplicate service names: api",
        ),
    ],
)
def test_invalid_services_are_rejected(tmp_path: Path, services: str, expected: str) -> None:
    path = write_config(tmp_path, f"services: {services}\n")

    with pytest.raises(ConfigError, match=expected):
        load_config(path)


@pytest.mark.parametrize(
    "text", ["services: []\n", "services:\n", "monitor:\n  concurrency: 2\n", ""]
)
def test_config_without_services_is_valid(tmp_path: Path, text: str) -> None:
    # Services can be added later from the dashboard.
    assert load_config(write_config(tmp_path, text)).services == ()


def test_missing_file(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="not found"):
        load_config(tmp_path / "missing.yaml")


def test_invalid_yaml(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="Invalid YAML"):
        load_config(write_config(tmp_path, "services: [unclosed\n"))


def test_yaml_must_be_a_mapping(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="mapping"):
        load_config(write_config(tmp_path, "- just\n- a list\n"))


# ------------------------------------------------------------------ settings / .env


def test_settings_defaults_are_safe() -> None:
    settings = load_settings()

    assert settings.api_host == "127.0.0.1"
    assert settings.log_format == "text"
    assert settings.enabled_channels == ()


def test_settings_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("UPTIME_API_PORT", "9090")
    monkeypatch.setenv("UPTIME_DB_PATH", "/var/lib/uptime/uptime.db")
    monkeypatch.setenv("LOG_FORMAT", "json")
    monkeypatch.setenv("SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("SMTP_FROM", "alerts@example.com")
    monkeypatch.setenv("SMTP_TO", "a@example.com, b@example.com,")

    settings = load_settings()

    assert settings.api_port == 9090
    assert settings.db_path == Path("/var/lib/uptime/uptime.db")
    assert settings.log_format == "json"
    assert settings.smtp_recipients == ("a@example.com", "b@example.com")
    assert settings.enabled_channels == ("email",)


def test_cli_overrides_beat_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("UPTIME_API_PORT", "9090")

    assert load_settings(api_port=7000).api_port == 7000


def test_settings_read_dotenv_file(tmp_path: Path) -> None:
    # The autouse fixture runs every test inside tmp_path, where .env is looked up.
    (tmp_path / ".env").write_text(
        "DISCORD_WEBHOOK_URL=https://discord.com/api/webhooks/1/very-secret-value\n"
        "TELEGRAM_CHAT_ID=\n",  # empty values are ignored
        encoding="utf-8",
    )

    settings = load_settings()

    assert settings.enabled_channels == ("discord",)
    assert "very-secret-value" not in repr(settings)  # secrets are masked


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({"TELEGRAM_BOT_TOKEN": "123:secret-value"}, "must be set together"),
        ({"TELEGRAM_BOT_TOKEN": "123:secret-value", "TELEGRAM_CHAT_ID": "me"}, "TELEGRAM_CHAT_ID"),
        ({"DISCORD_WEBHOOK_URL": "http://discord.com/api/webhooks/1/x"}, "https://"),
        ({"SMTP_HOST": "smtp.example.com"}, "SMTP_FROM and SMTP_TO"),
        (
            {
                "SMTP_HOST": "smtp.example.com",
                "SMTP_FROM": "a@x.io",
                "SMTP_TO": "b@x.io",
                "SMTP_USERNAME": "user",
            },
            "SMTP_USERNAME and SMTP_PASSWORD",
        ),
        ({"LOG_FORMAT": "xml"}, "LOG_FORMAT"),
        ({"UPTIME_API_PORT": "70000"}, "api_port"),
    ],
)
def test_invalid_settings(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, str], expected: str
) -> None:
    for key, value in env.items():
        monkeypatch.setenv(key, value)

    with pytest.raises(ConfigError, match=expected) as excinfo:
        load_settings()

    assert "secret-value" not in str(excinfo.value)
