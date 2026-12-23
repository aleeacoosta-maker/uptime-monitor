"""PhoneBox integration: payload, publisher, settings and the bundled plugin package."""

import asyncio
import importlib.util
import json
import logging
import re
import shutil
import sys
import zipfile
from datetime import timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest
import respx

from tests.factories import (
    GLANCES_URL,
    PROJECT_ROOT,
    T0,
    URL,
    make_host,
    make_result,
    make_service,
)
from uptime_monitor import __version__
from uptime_monitor.config import AppConfig, ConfigError, Settings, load_settings
from uptime_monitor.core.checker import HttpChecker
from uptime_monitor.core.glances import GlancesClient
from uptime_monitor.core.reporting import build_summaries
from uptime_monitor.domain.models import (
    Incident,
    LatencyStats,
    ServiceStatus,
    ServiceSummary,
)
from uptime_monitor.integrations import phonebox
from uptime_monitor.integrations.phonebox import (
    MAX_SERVICES,
    MAX_TEXT_LENGTH,
    PhoneboxPublisher,
    build_payload,
    describe_cause,
    ttl_seconds,
)
from uptime_monitor.notifications.dispatcher import NotificationDispatcher
from uptime_monitor.scheduler import Monitor
from uptime_monitor.storage.repository import SQLiteRepository

PUSH_URL = "http://127.0.0.1:8765/api/push/uptime-monitor"
PLUGIN_DIR = PROJECT_ROOT / "integrations" / "phonebox" / "uptime-monitor"


def make_summary(
    name: str = "api", status: ServiceStatus = ServiceStatus.UP, **overrides: Any
) -> ServiceSummary:
    success = status is not ServiceStatus.DOWN
    data: dict[str, Any] = {
        "name": name,
        "url": URL,
        "status": status,
        "last_check": make_result(service_name=name, success=success, latency_ms=123.456),
        "uptime_24h": 99.87654,
        "uptime_7d": 99.9,
        "uptime_30d": 99.95,
        "latency_24h": LatencyStats(avg_ms=100.0, p95_ms=150.0, samples=10),
        "ssl_expires_at": None,
        "open_incident": None,
        "hourly_uptime": (),
        "recent_latencies": (),
    }
    return ServiceSummary(**(data | overrides))


def down_summary(name: str, reason: str = "HTTP 503 inesperado (esperado: 200)") -> ServiceSummary:
    incident = Incident(
        id=1, service_name=name, started_at=T0 - timedelta(minutes=5), reason=reason
    )
    return make_summary(name, ServiceStatus.DOWN, open_incident=incident)


# ---------- Payload ----------


def test_payload_all_up() -> None:
    payload = build_payload([make_summary("web"), make_summary("api")], T0, interval_seconds=15)

    assert payload["value"] == "Todo operativo"
    assert payload["sub"] == "2/2 servicios OK"
    assert payload["status"] == "up"
    assert (payload["total"], payload["up"], payload["down"]) == (2, 2, 0)
    assert payload["services"][0] == {
        "name": "web",
        "status": "up",
        "uptime_24h": 99.88,
        "latency_ms": 123.5,
        "down_since": None,
        "reason": None,
        "cause": None,
    }
    assert payload["generated_at"] == T0.isoformat()
    assert payload["interval_seconds"] == 15
    assert payload["ttl"] == 60
    json.dumps(payload)  # must be JSON serializable as is


def test_payload_lists_failures_first_with_reason_and_start() -> None:
    payload = build_payload(
        [make_summary("web"), down_summary("pagos"), make_summary("new", ServiceStatus.UNKNOWN)],
        T0,
        interval_seconds=15,
    )

    assert payload["value"] == "1 caído"
    assert payload["sub"] == "pagos"
    assert payload["status"] == "down"
    assert [service["name"] for service in payload["services"]] == ["pagos", "new", "web"]
    pagos = payload["services"][0]
    assert pagos["down_since"] == (T0 - timedelta(minutes=5)).isoformat()
    assert pagos["reason"] == "HTTP 503 inesperado (esperado: 200)"
    assert pagos["cause"] == {"kind": "http", "status": "503", "expected": "200"}


def test_payload_counts_several_failures() -> None:
    payload = build_payload([down_summary("a"), down_summary("b")], T0, interval_seconds=15)

    assert payload["value"] == "2 caídos"
    assert payload["sub"] == "a, b"


def test_payload_failed_check_without_incident_reports_the_check_error() -> None:
    summary = make_summary(
        "web",
        ServiceStatus.UP,
        last_check=make_result(service_name="web", success=False, error="Timeout tras 5s"),
    )

    entry = build_payload([summary], T0, interval_seconds=15)["services"][0]

    assert entry["reason"] == "Timeout tras 5s"


def test_payload_without_data() -> None:
    summary = make_summary("new", ServiceStatus.UNKNOWN, last_check=None, uptime_24h=None)

    payload = build_payload([summary], T0, interval_seconds=15)

    assert payload["value"] == "Sin datos"
    assert payload["status"] == "unknown"
    assert payload["services"][0]["latency_ms"] is None
    assert payload["services"][0]["uptime_24h"] is None


def test_payload_without_services_points_to_the_dashboard() -> None:
    payload = build_payload([], T0, interval_seconds=15)

    assert payload["value"] == "Sin enlaces"
    assert "+" in payload["sub"]
    assert (payload["total"], payload["services"]) == (0, [])


def test_payload_is_bounded() -> None:
    summaries = [down_summary(f"svc-{index}", reason="x" * 500) for index in range(80)]

    payload = build_payload(summaries, T0, interval_seconds=15)

    assert len(payload["services"]) == MAX_SERVICES
    assert len(payload["sub"]) == MAX_TEXT_LENGTH
    assert all(len(service["reason"]) == MAX_TEXT_LENGTH for service in payload["services"])
    assert len(json.dumps(payload).encode()) < 64 * 1024


@pytest.mark.parametrize(("interval", "ttl"), [(5, 60), (15, 60), (30, 120), (600, 2400)])
def test_ttl_covers_several_missed_pushes(interval: float, ttl: int) -> None:
    assert ttl_seconds(interval) == ttl


# ---------- Causes: the errors as data, so the plugin can translate them ----------


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        (httpx.Response(503), {"kind": "http", "status": "503", "expected": "200, 204"}),
        (httpx.Response(200, text="nope"), {"kind": "keyword"}),
        (httpx.ReadTimeout("slow"), {"kind": "timeout", "seconds": "2.5"}),
        (httpx.TooManyRedirects("loop"), {"kind": "redirects"}),
        (httpx.ConnectError("[Errno 11001] getaddrinfo failed"), {"kind": "dns"}),
        (httpx.ConnectError("[Errno -2] Name or service not known"), {"kind": "dns"}),
        (
            httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED] certificate has expired"),
            {"kind": "certificate"},
        ),
        (httpx.ConnectError("All connection attempts failed"), {"kind": "connection"}),
        (httpx.ReadError("reset"), None),
    ],
)
@respx.mock
async def test_every_checker_error_has_a_cause(
    client: httpx.AsyncClient, answer: httpx.Response | Exception, expected: dict[str, str] | None
) -> None:
    route = respx.get(URL)
    if isinstance(answer, Exception):
        route.mock(side_effect=answer)
    else:
        route.mock(return_value=answer)
    service = make_service(
        retries=0, timeout_seconds=2.5, expected_status=[200, 204], keyword="ready"
    )

    result = await HttpChecker(client).check(service)

    assert result.error
    assert describe_cause(result.error) == expected


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        (httpx.ConnectError("refused"), {"kind": "offline"}),
        (httpx.ConnectTimeout("slow"), {"kind": "timeout", "seconds": "5"}),
        (httpx.ReadError("reset"), {"kind": "connection"}),
        (httpx.Response(401), {"kind": "auth"}),
        (httpx.Response(500), {"kind": "status", "status": "500"}),
    ],
)
@respx.mock
async def test_every_glances_error_has_a_cause(
    client: httpx.AsyncClient, answer: httpx.Response | Exception, expected: dict[str, str]
) -> None:
    route = respx.route(url__startswith=GLANCES_URL)
    if isinstance(answer, Exception):
        route.mock(side_effect=answer)
    else:
        route.mock(return_value=answer)

    sample = await GlancesClient(client).sample(make_host(timeout_seconds=5))

    assert sample.error
    assert describe_cause(sample.error) == expected


@pytest.mark.parametrize("reason", [None, "", "Something new", "HTTP 503"])
def test_unknown_errors_have_no_cause(reason: str | None) -> None:
    assert describe_cause(reason) is None


def test_every_cause_has_a_text_in_the_plugin() -> None:
    texts = {key for key in english_texts() if key.startswith("cause.")}

    assert texts == {f"cause.{kind}" for kind, _ in phonebox._CAUSES}


# ---------- Publisher ----------


@respx.mock
async def test_publisher_posts_json(client: httpx.AsyncClient) -> None:
    route = respx.post(PUSH_URL).mock(return_value=httpx.Response(200, json={"ok": True}))
    publisher = PhoneboxPublisher(client, PUSH_URL, interval_seconds=15)

    assert await publisher.publish([down_summary("pagos")], T0) is True

    request = route.calls.last.request
    assert request.headers["Content-Type"] == "application/json"
    assert request.headers["User-Agent"] == "uptime-monitor-tests"
    body = json.loads(request.content)
    assert body["value"] == "1 caído"
    assert body["ttl"] == 60


@respx.mock
async def test_publisher_logs_a_failure_streak_once_and_the_recovery(
    client: httpx.AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    route = respx.post(PUSH_URL)
    route.side_effect = [
        httpx.ConnectError("connection refused"),
        httpx.Response(500),
        httpx.Response(200),
    ]
    publisher = PhoneboxPublisher(client, PUSH_URL, interval_seconds=15)

    with caplog.at_level(logging.INFO, logger="uptime_monitor.integrations.phonebox"):
        results = [await publisher.publish([make_summary()], T0) for _ in range(3)]

    assert results == [False, False, True]
    messages = [(record.levelname, record.getMessage()) for record in caplog.records]
    assert messages == [
        ("WARNING", "PhoneBox push failed"),
        ("INFO", "PhoneBox push restored"),
    ]
    assert caplog.records[0].__dict__["error"] == "ConnectError"
    assert "8765" not in caplog.text


@respx.mock
async def test_publisher_reports_http_status(
    client: httpx.AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    respx.post(PUSH_URL).mock(return_value=httpx.Response(413))
    publisher = PhoneboxPublisher(client, PUSH_URL, interval_seconds=15)

    with caplog.at_level(logging.WARNING):
        assert await publisher.publish([make_summary()], T0) is False

    assert caplog.records[0].__dict__["error"] == "HTTP 413"


@respx.mock
async def test_monitor_publishes_while_running(
    client: httpx.AsyncClient, repository: SQLiteRepository
) -> None:
    config = AppConfig.model_validate({"services": [{"name": "api", "url": URL, "retries": 0}]})
    respx.get(URL).mock(return_value=httpx.Response(200))
    stop = asyncio.Event()

    def pushed(_request: httpx.Request) -> httpx.Response:
        stop.set()
        return httpx.Response(200)

    route = respx.post(PUSH_URL).mock(side_effect=pushed)
    monitor = Monitor(
        config,
        HttpChecker(client, concurrency=1),
        repository,
        NotificationDispatcher([]),
        clock=lambda: T0,
        phonebox=PhoneboxPublisher(client, PUSH_URL, interval_seconds=15),
    )

    async with asyncio.timeout(5):
        await monitor.run(stop)

    body = json.loads(route.calls.last.request.content)
    assert body["total"] == 1
    assert body["services"][0]["name"] == "api"
    assert body["generated_at"] == T0.isoformat()


# ---------- Settings ----------


def test_phonebox_disabled_by_default() -> None:
    assert Settings().phonebox_push_url is None


def test_phonebox_push_url_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PHONEBOX_URL", "http://127.0.0.1:8765/")
    monkeypatch.setenv("PHONEBOX_KEY", "uptime-monitor.casa")
    monkeypatch.setenv("PHONEBOX_INTERVAL_SECONDS", "30")

    settings = Settings()

    assert settings.phonebox_push_url == "http://127.0.0.1:8765/api/push/uptime-monitor.casa"
    assert settings.phonebox_interval_seconds == 30


@pytest.mark.parametrize(
    ("variables", "field"),
    [
        ({"PHONEBOX_URL": "ftp://127.0.0.1"}, "PHONEBOX_URL"),
        ({"PHONEBOX_URL": "http://127.0.0.1:8765", "PHONEBOX_KEY": ".."}, "PHONEBOX_KEY"),
        ({"PHONEBOX_URL": "http://127.0.0.1:8765", "PHONEBOX_KEY": "a/b"}, "PHONEBOX_KEY"),
        ({"PHONEBOX_INTERVAL_SECONDS": "1"}, "PHONEBOX_INTERVAL_SECONDS"),
    ],
)
def test_invalid_phonebox_settings(
    monkeypatch: pytest.MonkeyPatch, variables: dict[str, str], field: str
) -> None:
    for name, value in variables.items():
        monkeypatch.setenv(name, value)

    with pytest.raises(ConfigError, match=field):
        load_settings()


# ---------- Light summaries for the push ----------


def test_light_summaries_keep_what_the_push_needs(repository: SQLiteRepository) -> None:
    for minutes in (30, 20, 10):
        repository.save_check(
            make_result(
                at=T0 - timedelta(minutes=minutes),
                latency_ms=100 + minutes,
                ssl_expires_at=T0 + timedelta(days=40),
            )
        )
    services = AppConfig.model_validate({"services": [{"name": "api", "url": URL}]}).services

    (light,) = build_summaries(repository, services, T0, detail=False)
    (full,) = build_summaries(repository, services, T0)

    assert (light.status, light.last_check, light.uptime_24h, light.open_incident) == (
        full.status,
        full.last_check,
        full.uptime_24h,
        full.open_incident,
    )
    assert build_payload([light], T0, interval_seconds=15) == build_payload(
        [full], T0, interval_seconds=15
    )
    assert (light.uptime_7d, light.uptime_30d, light.ssl_expires_at) == (None, None, None)
    assert (light.hourly_uptime, light.recent_latencies, light.latency_24h.samples) == ((), (), 0)
    assert full.latency_24h.samples == 3
    assert full.ssl_expires_at is not None


# ---------- Plugin package (checked with scripts/build_phonebox_plugin.py) ----------


def load_builder() -> ModuleType:
    """The packaging script, imported from its file (``scripts/`` is not a package)."""
    path = PROJECT_ROOT / "scripts" / "build_phonebox_plugin.py"
    spec = importlib.util.spec_from_file_location("build_phonebox_plugin", path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


builder = load_builder()


def load_manifest() -> dict[str, Any]:
    manifest: dict[str, Any] = json.loads((PLUGIN_DIR / "plugin.json").read_text("utf-8"))
    return manifest


def plugin_copy(tmp_path: Path) -> Path:
    folder = tmp_path / PLUGIN_DIR.name
    shutil.copytree(PLUGIN_DIR, folder)
    return folder


def edit_manifest(folder: Path, change: Any) -> None:
    path = folder / "plugin.json"
    manifest = json.loads(path.read_text("utf-8"))
    change(manifest)
    path.write_text(json.dumps(manifest), "utf-8")


def problems_of(folder: Path) -> str:
    with pytest.raises(builder.PluginError) as caught:
        builder.check_plugin(folder)
    return "\n".join(caught.value.problems)


def test_plugin_follows_phonebox_rules() -> None:
    manifest = builder.check_plugin(PLUGIN_DIR)

    assert manifest == load_manifest()
    assert manifest["id"] == PLUGIN_DIR.name
    assert "en" in manifest["locales"]


def test_plugin_monitor_and_changelog_share_the_version() -> None:
    changelog = (PROJECT_ROOT / "CHANGELOG.md").read_text("utf-8")

    assert load_manifest()["version"] == __version__
    assert f"## [{__version__}]" in changelog


def test_plugin_reads_the_key_the_monitor_pushes_by_default() -> None:
    manifest = load_manifest()
    reads = manifest["reads"]["push"]
    key_option = next(
        option for option in manifest["widgets"][0]["options"] if option["key"] == "key"
    )

    assert len(reads) <= 32
    assert Settings().phonebox_key == key_option["default"]
    assert key_option["default"] in reads
    assert "uptime-monitor.*" in reads


def english_texts() -> dict[str, str]:
    """The ``EN`` dictionary of status.js: every text the widget can show."""
    source = (PLUGIN_DIR / "status.js").read_text("utf-8")
    block = re.search(r"var EN = \{(.*?)\n  \};", source, re.S)
    assert block is not None
    pairs = re.findall(r'^\s+"?([a-z0-9.-]+)"?: "([^"\\]*)",$', block.group(1), re.M)
    return dict(pairs)


# The product name and the units read the same in every language the plugin has.
SAME_IN_EVERY_LANGUAGE = {"title", "ms", "s", "celsius"}


def placeholders(text: str) -> set[str]:
    return set(re.findall(r"\{(\w+)\}", text))


def test_every_widget_text_is_translated_with_its_placeholders() -> None:
    texts = english_texts()
    assert len(texts) == 42

    for code in load_manifest()["locales"]:
        locale = json.loads((PLUGIN_DIR / "locales" / f"{code}.json").read_text("utf-8"))
        ui = {k.removeprefix("ui."): v for k, v in locale.items() if k.startswith("ui.")}
        assert set(ui) == set(texts) - SAME_IN_EVERY_LANGUAGE, code
        for key, value in ui.items():
            assert placeholders(value) == placeholders(texts[key]), (code, key)


def test_english_locale_matches_the_built_in_texts() -> None:
    english = json.loads((PLUGIN_DIR / "locales" / "en.json").read_text("utf-8"))
    manifest = load_manifest()

    assert english["name"] == manifest["name"]
    assert english["description"] == manifest["description"]
    for key, value in english_texts().items():
        if key not in SAME_IN_EVERY_LANGUAGE:
            assert english[f"ui.{key}"] == value, key


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        (lambda m: m.update(store="yes"), "unknown field 'store'"),
        (lambda m: m.update(version="2"), "SemVer"),
        (lambda m: m.update(locales=["es"]), "must include 'en'"),
        (lambda m: m.update(locales=["en", "xx"]), "'xx' is not one of PhoneBox's languages"),
        (lambda m: m["widgets"][0].update(w=20), "sizes must fit"),
        (
            lambda m: m["widgets"][0]["options"].append({"key": "c", "label": "C", "type": "app"}),
            "type 'app'",
        ),
        (lambda m: m["widgets"][0]["options"][1].update(default="nope"), "one of the choices"),
        (lambda m: m["reads"].update(state=["clipboard"]), "reads.state"),
        (lambda m: m.update(homepage="http://example.com"), "https://"),
    ],
)
def test_checker_rejects_a_broken_manifest(tmp_path: Path, change: Any, expected: str) -> None:
    folder = plugin_copy(tmp_path)
    edit_manifest(folder, change)

    assert expected in problems_of(folder)


@pytest.mark.parametrize(
    ("file", "text", "expected"),
    [
        ("status.js", "var f = function () { return [1].map(x => x); };", "arrow function"),
        ("status.js", "let a = 1;", "let/const"),
        ("status.js", "document.body.innerHTML = '';", "innerHTML"),
        ("status.js", "fetch('https://example.com/');", "network"),
        ("status.html", "<link rel=stylesheet href=x.css>", "refuses '<link'"),
        ("status.css", "@import url(x.css);", "refuses '@import'"),
        ("README.md", "Mine runs at 192.168.1.20.", "private IP address"),
        ("README.md", "Write to someone@example.org.", "e-mail address"),
        ("status.js", "// C:\\Users\\someone\\phonebox", "user folder"),
    ],
)
def test_checker_finds_code_and_data_that_must_not_ship(
    tmp_path: Path, file: str, text: str, expected: str
) -> None:
    folder = plugin_copy(tmp_path)
    with (folder / file).open("a", encoding="utf-8") as handle:
        handle.write("\n" + text + "\n")

    assert expected in problems_of(folder)


def test_checker_ignores_es6_words_inside_strings_and_comments(tmp_path: Path) -> None:
    folder = plugin_copy(tmp_path)
    with (folder / "status.js").open("a", encoding="utf-8") as handle:
        handle.write('\n// let the arrow => stay in a comment\nvar s = "const `x` => y";\n')

    builder.check_plugin(folder)


def test_checker_rejects_files_phonebox_refuses(tmp_path: Path) -> None:
    folder = plugin_copy(tmp_path)
    (folder / "notes.txt").write_text("hello", "utf-8")
    (folder / "locales" / "nl.json").write_text("{}", "utf-8")
    (folder / "big.js").write_bytes(b"// filler\n" * 60_000)

    problems = problems_of(folder)

    assert "notes.txt: this file type is not allowed" in problems
    assert "locales/nl.json: not listed in plugin.json" in problems
    assert "big.js: 600000 bytes" in problems


def test_checker_wants_the_same_texts_in_every_language(tmp_path: Path) -> None:
    folder = plugin_copy(tmp_path)
    path = folder / "locales" / "de.json"
    german = json.loads(path.read_text("utf-8"))
    del german["ui.down"]
    german["widgets.status.options.nope.label"] = "?"
    path.write_text(json.dumps(german), "utf-8")

    problems = problems_of(folder)

    assert "locales/de.json: differs from en.json (missing ['ui.down']" in problems
    assert "'widgets.status.options.nope.label' does not name a text of this plugin" in problems


def test_build_writes_a_reproducible_zip_of_the_plugin(tmp_path: Path) -> None:
    first = builder.build(PLUGIN_DIR, tmp_path / "one")
    second = builder.build(PLUGIN_DIR, tmp_path / "two")

    assert first.name == f"phonebox-uptime-monitor-{load_manifest()['version']}.zip"
    assert first.read_bytes() == second.read_bytes()
    with zipfile.ZipFile(first) as archive:
        names = archive.namelist()
        assert archive.read("plugin.json") == (PLUGIN_DIR / "plugin.json").read_bytes()
    expected = [p.relative_to(PLUGIN_DIR).as_posix() for p in builder.plugin_files(PLUGIN_DIR)]
    assert names == expected
    assert {"plugin.json", "status.js", "locales/en.json", "LICENSE", "README.md"} <= set(names)


def test_build_refuses_a_broken_plugin(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    folder = plugin_copy(tmp_path)
    edit_manifest(folder, lambda m: m.update(api=2))

    with pytest.raises(builder.PluginError):
        builder.build(folder, tmp_path / "dist")
    assert not (tmp_path / "dist").exists()
    assert builder.main(["--check"]) == 0
    assert "follows PhoneBox's plugin rules" in capsys.readouterr().out
