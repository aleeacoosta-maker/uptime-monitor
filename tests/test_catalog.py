"""Service catalog: adding and removing services at runtime, persisted to config.yaml."""

from pathlib import Path

import pytest

from uptime_monitor.catalog import (
    CatalogReadOnlyError,
    ServiceCatalog,
    ServiceCatalogError,
    ServiceExistsError,
    ServiceNotFoundError,
    derive_name,
    normalize_url,
    replace_services_block,
    unique_name,
)
from uptime_monitor.config import AppConfig, load_config

CONFIG_TEXT = """\
# Header comment that must survive.
monitor:
  concurrency: 4   # inline comment

# Defaults for every service.
defaults:
  interval_seconds: 30

# Services to monitor.
services:
  - name: example
    url: https://example.com
    keyword: "Example Domain"   # lost on rewrite: the block is regenerated

# Trailing notes stay too.
"""


@pytest.fixture
def config_path(tmp_path: Path) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(CONFIG_TEXT, encoding="utf-8", newline="\n")
    return path


@pytest.fixture
def catalog(config_path: Path) -> ServiceCatalog:
    return ServiceCatalog(load_config(config_path), config_path)


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("ejemplo.com", "https://ejemplo.com"),
        ("  https://a.example.com/x  ", "https://a.example.com/x"),
        ("http://localhost:3000", "http://localhost:3000"),
    ],
)
def test_normalize_url(url: str, expected: str) -> None:
    assert normalize_url(url) == expected


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://www.example.com/path", "example.com"),
        ("http://localhost:3000", "localhost-3000"),
        ("https://xn--espaol-zwa.es", "xn--espaol-zwa.es"),
        ("https://", "servicio"),
    ],
)
def test_derive_name(url: str, expected: str) -> None:
    assert derive_name(url) == expected


def test_unique_name_adds_a_suffix() -> None:
    assert unique_name("web", set()) == "web"
    assert unique_name("Web", {"web", "web-2"}) == "Web-3"


def test_add_persists_and_keeps_the_rest_of_the_file(
    catalog: ServiceCatalog, config_path: Path
) -> None:
    calls: list[str] = []
    catalog.subscribe(lambda: calls.append("changed"))

    service = catalog.add("www.github.com/explore")

    assert service.name == "github.com"
    assert str(service.url) == "https://www.github.com/explore"
    assert service.interval_seconds == 30  # the defaults apply to new services
    assert [s.name for s in catalog.services] == ["example", "github.com"]
    assert calls == ["changed"]

    text = config_path.read_text(encoding="utf-8")
    assert text.startswith("# Header comment that must survive.\nmonitor:\n  concurrency: 4   #")
    assert "# Defaults for every service.\ndefaults:\n  interval_seconds: 30\n" in text
    assert "# Services to monitor.\nservices:\n" in text
    assert text.endswith("\n# Trailing notes stay too.\n")
    reloaded = load_config(config_path)
    assert reloaded == catalog.config
    assert reloaded.services[0].keyword == "Example Domain"
    assert "interval_seconds" not in text.split("services:")[1]  # defaults are not copied


def test_add_with_a_name_and_duplicates(catalog: ServiceCatalog) -> None:
    assert catalog.add("https://a.example.com", "Mi web").name == "Mi web"

    with pytest.raises(ServiceExistsError, match="mi web"):
        catalog.add("https://b.example.com", "mi web")
    assert catalog.add("https://example.com").name == "example.com"  # derived names never clash
    assert catalog.add("https://example.com/otra").name == "example.com-2"


@pytest.mark.parametrize(
    ("url", "name", "message"),
    [
        ("ftp://files.example.com", None, "La URL no es válida"),
        ("https://exa mple.com", None, "La URL no es válida"),
        ("https://ok.example.com", "a/b", "El nombre no es válido"),
        ("https://ok.example.com", "x" * 65, "El nombre no es válido"),
    ],
)
def test_add_rejects_invalid_input_without_touching_the_file(
    catalog: ServiceCatalog, config_path: Path, url: str, name: str | None, message: str
) -> None:
    with pytest.raises(ServiceCatalogError, match=message):
        catalog.add(url, name)

    assert config_path.read_text(encoding="utf-8") == CONFIG_TEXT
    assert [s.name for s in catalog.services] == ["example"]


def test_remove_down_to_an_empty_list(catalog: ServiceCatalog, config_path: Path) -> None:
    calls: list[str] = []
    catalog.subscribe(lambda: calls.append("changed"))

    assert catalog.remove("EXAMPLE") == "example"

    assert catalog.services == ()
    assert calls == ["changed"]
    text = config_path.read_text(encoding="utf-8")
    assert "services: []  # añade enlaces con el botón + del dashboard\n" in text
    assert text.endswith("\n# Trailing notes stay too.\n")
    assert load_config(config_path).services == ()
    with pytest.raises(ServiceNotFoundError):
        catalog.remove("example")


def test_edits_made_by_hand_meanwhile_are_kept(catalog: ServiceCatalog, config_path: Path) -> None:
    config_path.write_text(
        CONFIG_TEXT.replace(
            "# Trailing", "  - name: manual\n    url: https://manual.example.com\n\n# Trailing"
        ),
        encoding="utf-8",
    )

    catalog.add("https://new.example.com")

    assert [s.name for s in catalog.services] == ["example", "manual", "new.example.com"]


def test_a_broken_file_is_reported_and_left_alone(
    catalog: ServiceCatalog, config_path: Path
) -> None:
    config_path.write_text("services: [unclosed\n", encoding="utf-8")

    with pytest.raises(ServiceCatalogError, match=r"Corrige config\.yaml"):
        catalog.add("https://new.example.com")

    assert config_path.read_text(encoding="utf-8") == "services: [unclosed\n"


def test_crlf_line_endings_and_bom_are_preserved(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_bytes(
        b"\xef\xbb\xbf# win\r\nservices:\r\n  - name: a\r\n    url: https://a.example\r\n"
    )
    catalog = ServiceCatalog(load_config(path), path)

    catalog.add("https://b.example")

    raw = path.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf# win\r\nservices:\r\n")
    assert b"\n" not in raw.replace(b"\r\n", b"")
    assert [s.name for s in load_config(path).services] == ["a", "b.example"]


def test_in_memory_catalog_is_read_only() -> None:
    catalog = ServiceCatalog(AppConfig())

    assert not catalog.editable
    with pytest.raises(CatalogReadOnlyError):
        catalog.add("https://a.example.com")


def test_replace_appends_a_block_when_there_is_none() -> None:
    assert (
        replace_services_block("", [])
        == "services: []  # añade enlaces con el botón + del dashboard\n"
    )
    text = replace_services_block("monitor:\n  concurrency: 2", [{"name": "a", "url": "https://a"}])
    assert text.startswith("monitor:\n  concurrency: 2\n\nservices:\n")
    assert "  - name: a\n    url: https://a\n" in text


def test_hosts_are_kept_and_their_names_are_taken(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    hosts = "hosts:\n  - name: zimablade\n    url: http://192.168.1.50:61208  # mi servidor\n"
    path.write_text(f"services: []\n\n{hosts}", encoding="utf-8", newline="\n")
    catalog = ServiceCatalog(load_config(path), path)

    assert catalog.add("http://zimablade").name == "zimablade-2"  # derived: avoids the host
    with pytest.raises(ServiceExistsError, match="Ya hay un equipo llamado «ZimaBlade»"):
        catalog.add("https://b.example.com", "ZimaBlade")
    catalog.remove("zimablade-2")

    text = path.read_text(encoding="utf-8")
    assert text.endswith(f"\n\n{hosts}")  # the hosts block, comments included, is untouched
    assert [host.name for host in catalog.config.hosts] == ["zimablade"]
