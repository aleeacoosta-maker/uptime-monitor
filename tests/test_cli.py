"""CLI sub-commands, exit codes and output."""

import io
import sys
from datetime import timedelta
from pathlib import Path

import pytest
import respx

from tests.factories import PROJECT_ROOT, make_result
from uptime_monitor import __version__
from uptime_monitor.cli import EXIT_CONFIG_ERROR, EXIT_FAILURE, EXIT_OK, main
from uptime_monitor.domain.models import utc_now
from uptime_monitor.storage.repository import SQLiteRepository

CONFIG = """
services:
  - name: api
    url: https://api.example.com/health
    retries: 0
  - name: web
    url: https://web.example.com
    retries: 0
"""


@pytest.fixture(autouse=True)
def _wide_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    """Rich wraps tables to the terminal width; keep rows on one line for assertions."""
    monkeypatch.setenv("COLUMNS", "200")


@pytest.fixture
def config_path(tmp_path: Path) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(CONFIG, encoding="utf-8")
    return path


def test_validate_config_with_example(capsys: pytest.CaptureFixture[str]) -> None:
    code = main(["-c", str(PROJECT_ROOT / "config.example.yaml"), "validate-config"])

    out = capsys.readouterr().out
    assert code == EXIT_OK
    assert "Configuración válida" in out
    assert "3 servicio(s)" in out
    assert "ninguna" in out  # no notification channel configured


def test_output_redirected_to_a_legacy_encoding(
    config_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows uses cp1252 for redirected output, which cannot encode the check mark."""
    raw = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(raw, encoding="cp1252"))

    code = main(["-c", str(config_path), "validate-config"])

    sys.stdout.flush()
    assert code == EXIT_OK
    assert "Configuración válida" in raw.getvalue().decode("cp1252")


def test_invalid_config_exits_with_code_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "broken.yaml"
    path.write_text("services:\n  - name: a\n    url: nope\n", encoding="utf-8")

    code = main(["-c", str(path), "validate-config"])

    err = capsys.readouterr().err
    assert code == EXIT_CONFIG_ERROR
    assert "Configuración inválida" in err
    assert "services.0.url" in err


@pytest.mark.parametrize("command", ["validate-config", "check-once", "status"])
def test_commands_without_services_point_to_the_dashboard(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], command: str
) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("services: []\n", encoding="utf-8")

    code = main(["-c", str(path), "--db", str(tmp_path / "uptime.db"), command])

    out = capsys.readouterr().out
    assert code == EXIT_OK
    assert "Aún no hay webs que vigilar" in out
    assert "─" not in out  # no empty table


def test_missing_config_exits_with_code_2(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["-c", "nope.yaml", "validate-config"]) == EXIT_CONFIG_ERROR
    assert "not found" in capsys.readouterr().err


def test_check_once_success(
    respx_mock: respx.MockRouter, config_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    respx_mock.get("https://api.example.com/health").respond(200)
    respx_mock.get("https://web.example.com/").respond(200)

    code = main(["-c", str(config_path), "check-once"])

    assert code == EXIT_OK
    assert "2 servicio(s) OK" in capsys.readouterr().out


def test_check_once_failure_exits_with_code_1(
    respx_mock: respx.MockRouter, config_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    respx_mock.get("https://api.example.com/health").respond(200)
    respx_mock.get("https://web.example.com/").respond(500)

    code = main(["-c", str(config_path), "check-once"])

    out = capsys.readouterr().out
    assert code == EXIT_FAILURE
    assert "1 de 2 servicio(s) con fallos" in out


def test_check_once_single_service(
    respx_mock: respx.MockRouter, config_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    route = respx_mock.get("https://web.example.com/").respond(200)

    code = main(["-c", str(config_path), "check-once", "--service", "web"])

    assert code == EXIT_OK
    assert route.call_count == 1
    assert "1 servicio(s) OK" in capsys.readouterr().out


def test_check_once_unknown_service(config_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["-c", str(config_path), "check-once", "-s", "ghost"]) == EXIT_CONFIG_ERROR
    assert "ghost" in capsys.readouterr().err


def test_status_without_database(config_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code = main(["-c", str(config_path), "--db", "missing.db", "status"])

    assert code == EXIT_OK
    assert "Aún no hay datos" in capsys.readouterr().out


def test_status_table(
    tmp_path: Path, config_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db_path = tmp_path / "uptime.db"
    repository = SQLiteRepository(db_path)
    repository.save_check(make_result(at=utc_now() - timedelta(minutes=1), latency_ms=87))
    repository.close()

    code = main(["-c", str(config_path), "--db", str(db_path), "status"])

    out = capsys.readouterr().out
    assert code == EXIT_OK
    assert "UP" in out
    assert "SIN DATOS" in out
    assert "87 ms" in out
    assert "100.00%" in out


def test_version(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(["--version"])

    assert excinfo.value.code == 0
    assert f"uptime-monitor {__version__}" in capsys.readouterr().out
