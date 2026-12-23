"""Glances client: API detection, parsing of each plugin and failure handling."""

import asyncio
import base64
from typing import Any

import httpx
import pytest
import respx
from pydantic import SecretStr

from tests.factories import GIB, GLANCES_URL, T0, glances_v4_documents, make_host, mock_glances
from uptime_monitor.core.glances import (
    GlancesClient,
    parse_disks,
    parse_temperature,
    parse_uptime,
)

# ------------------------------------------------------------------------------------ parsing


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ("3 days, 4:05:06", 273_906.0),
        ("1 day, 0:00:01", 86_401.0),
        ("0:46:38", 2_798.0),
        ({"seconds": 6113, "_levels": {}}, 6_113.0),
        (42, 42.0),
        ("mañana", None),
        (None, None),
        (-5, None),
    ],
)
def test_parse_uptime(payload: Any, expected: float | None) -> None:
    assert parse_uptime(payload) == expected


def test_parse_disks_keeps_real_disks_once() -> None:
    disks = parse_disks(glances_v4_documents()["fs"])

    assert [(disk.mount, disk.percent) for disk in disks] == [("/", 20.0), ("/mnt/data", 75.0)]
    # The container's "/" is an overlay: the device behind it comes from /etc/hosts.
    assert (disks[0].device, disks[0].fs_type) == ("/dev/sda2", "ext4")
    assert disks[1].total_bytes == 2000 * GIB
    assert disks[1].device == "/dev/sdb1"


def test_parse_disks_with_chosen_mounts_and_v5_shape() -> None:
    payload = {"data": glances_v4_documents()["fs"], "_key": "mnt_point"}

    disks = parse_disks(payload, ("/mnt/data", "/media/ram", "/missing"))

    assert [disk.mount for disk in disks] == ["/mnt/data", "/media/ram"]


def test_parse_disks_computes_a_missing_percent_and_skips_junk() -> None:
    payload = [
        {"mnt_point": "/a", "size": 200 * GIB, "used": 50 * GIB, "device_name": "/dev/x"},
        {"mnt_point": "/b", "size": 0, "used": 0},
        {"mnt_point": 7, "size": 100, "used": 1},
        "nonsense",
    ]

    (disk,) = parse_disks(payload)

    assert (disk.mount, disk.percent) == ("/a", 25.0)


# What the Glances app of ZimaOS reports: the data disk is only visible through the files the
# container gets bind-mounted, the squashfs system image is always full, and the boot and
# overlay partitions are tiny.
ZIMAOS_FS = [
    {"device_name": "/dev/root", "fs_type": "squashfs", "mnt_point": "/mnt",
     "size": 1_621_098_496, "used": 1_621_098_496, "percent": 100.0},
    {"device_name": "/dev/mmcblk0p7", "fs_type": "ext4", "mnt_point": "/mnt/overlay",
     "size": 85_852_160, "used": 343_040, "percent": 0.4},
    {"device_name": "/dev/mmcblk0p1", "fs_type": "vfat", "mnt_point": "/mnt/boot",
     "size": 129_007_616, "used": 774_144, "percent": 0.6},
    *(
        {"device_name": "/dev/sda1", "fs_type": "ext4", "mnt_point": mount,
         "size": 1_967_847_563_264, "used": 45_087_281_152, "percent": 2.3}
        for mount in ("/etc/resolv.conf", "/etc/hostname", "/etc/hosts")
    ),
]  # fmt: skip


def test_parse_disks_finds_the_host_disk_behind_the_zimaos_app() -> None:
    (disk,) = parse_disks(ZIMAOS_FS)

    assert (disk.mount, disk.device, disk.fs_type, disk.percent) == (
        "/dev/sda1", "/dev/sda1", "ext4", 2.3
    )  # fmt: skip
    assert disk.total_bytes == 1_967_847_563_264
    # Small partitions can still be chosen, and the host disk by its device name.
    chosen = parse_disks(ZIMAOS_FS, ("/mnt/boot", "/dev/sda1"))
    assert [(d.mount, d.percent) for d in chosen] == [("/mnt/boot", 0.6), ("/dev/sda1", 2.3)]


def test_parse_temperature_takes_the_hottest_sensor() -> None:
    assert parse_temperature(glances_v4_documents()["sensors"]) == (52.0, "Package id 0")
    fahrenheit = [{"label": "cpu", "value": 140, "unit": "F", "type": "temperature_core"}]
    assert parse_temperature({"data": fahrenheit}) == (60.0, "cpu")
    unplugged = [{"label": "x", "value": 0, "unit": "C", "type": "temperature_core"}]
    assert parse_temperature(unplugged) == (None, None)
    assert parse_temperature(None) == (None, None)


# ------------------------------------------------------------------------------------ client


async def test_sample_reads_every_plugin(
    respx_mock: respx.MockRouter, client: httpx.AsyncClient
) -> None:
    routes = mock_glances(respx_mock)
    glances = GlancesClient(client, clock=lambda: T0)

    sample = await glances.sample(make_host())

    assert sample.reachable, sample.error
    assert sample.sampled_at == T0
    assert (sample.cpu_percent, sample.cpu_cores, sample.load_1m) == (12.5, 4, 0.52)
    assert (sample.memory_percent, sample.memory_used_bytes) == (37.5, 6 * GIB)
    assert sample.memory_total_bytes == 16 * GIB
    assert (sample.temperature_c, sample.temperature_label) == (52.0, "Package id 0")
    assert sample.uptime_seconds == 273_906.0
    # Inside Docker the distro is the Glances image's (Alpine), the kernel is the host's.
    assert sample.os_name == "Linux 6.1.0"
    assert sample.hostname is None  # a Docker container id says nothing to the user
    assert [disk.mount for disk in sample.disks] == ["/", "/mnt/data"]
    assert sample.latency_ms is not None
    request = routes["cpu"].calls.last.request
    assert request.headers["accept"] == "application/json"
    assert request.headers["user-agent"] == "uptime-monitor-tests"
    assert "authorization" not in request.headers


async def test_falls_back_to_api_v5_and_remembers_it(
    respx_mock: respx.MockRouter, client: httpx.AsyncClient
) -> None:
    v4 = respx_mock.get(f"{GLANCES_URL}/api/4/cpu").mock(return_value=httpx.Response(404))
    v5_documents = glances_v4_documents(
        fs={"data": glances_v4_documents()["fs"]},
        sensors={"data": glances_v4_documents()["sensors"]},
        uptime={"seconds": 600},
        system={"hostname": "zima", "hr_name": "ZimaOS 1.3"},
    )
    mock_glances(respx_mock, v5_documents, version=5)
    glances = GlancesClient(client)

    first = await glances.sample(make_host())
    second = await glances.sample(make_host())

    assert first.reachable
    assert second.reachable
    assert (first.uptime_seconds, first.hostname, first.os_name) == (600.0, "zima", "ZimaOS 1.3")
    assert first.temperature_c == 52.0
    assert len(first.disks) == 2
    assert v4.call_count == 1


async def test_missing_optional_plugins_do_not_fail_the_sample(
    respx_mock: respx.MockRouter, client: httpx.AsyncClient
) -> None:
    documents = glances_v4_documents()
    for name in ("sensors", "fs", "uptime"):
        del documents[name]
    mock_glances(respx_mock, documents)
    respx_mock.get(f"{GLANCES_URL}/api/4/sensors").mock(return_value=httpx.Response(404))
    respx_mock.get(f"{GLANCES_URL}/api/4/fs").mock(return_value=httpx.Response(500))
    respx_mock.get(f"{GLANCES_URL}/api/4/uptime").mock(
        return_value=httpx.Response(200, text="<html>")
    )

    sample = await GlancesClient(client).sample(make_host())

    assert sample.reachable
    assert (sample.temperature_c, sample.uptime_seconds, sample.disks) == (None, None, ())
    assert sample.cpu_percent == 12.5


async def test_password_is_sent_as_basic_auth(
    respx_mock: respx.MockRouter, client: httpx.AsyncClient
) -> None:
    routes = mock_glances(respx_mock)
    asked: list[str] = []

    def secrets(name: str) -> SecretStr | None:
        asked.append(name)
        return SecretStr("s3cret")

    glances = GlancesClient(client, secrets=secrets)
    host = make_host(password_env="ZIMA_GLANCES_PASSWORD", username="admin")

    assert (await glances.sample(host)).reachable
    await glances.sample(host)

    expected = base64.b64encode(b"admin:s3cret").decode()
    assert routes["mem"].calls.last.request.headers["authorization"] == f"Basic {expected}"
    assert asked == ["ZIMA_GLANCES_PASSWORD"]  # read once, then cached


async def test_missing_password_is_reported(client: httpx.AsyncClient) -> None:
    glances = GlancesClient(client, secrets=lambda _name: None)

    sample = await glances.sample(make_host(password_env="ZIMA_GLANCES_PASSWORD"))

    assert not sample.reachable
    assert sample.error == "Falta la contraseña de Glances: define ZIMA_GLANCES_PASSWORD en .env"


@pytest.mark.parametrize(
    ("response", "error"),
    [
        (httpx.Response(401), "Glances pide contraseña (HTTP 401): configura password_env"),
        (httpx.Response(429), "Glances bloquea las peticiones por demasiados fallos (HTTP 429)"),
        (httpx.Response(500), "HTTP 500 al leer cpu"),
        (
            httpx.Response(200, text="<!doctype html><title>ZimaOS</title>"),
            "La respuesta no es JSON: ¿es la dirección de Glances (puerto 61208)?",
        ),
    ],
)
async def test_http_errors_are_explained(
    respx_mock: respx.MockRouter, client: httpx.AsyncClient, response: httpx.Response, error: str
) -> None:
    respx_mock.get(f"{GLANCES_URL}/api/4/cpu").mock(return_value=response)

    sample = await GlancesClient(client).sample(make_host())

    assert not sample.reachable
    assert sample.error == error
    assert sample.cpu_percent is None


async def test_wrong_password_is_reported(
    respx_mock: respx.MockRouter, client: httpx.AsyncClient
) -> None:
    respx_mock.get(f"{GLANCES_URL}/api/4/cpu").mock(return_value=httpx.Response(401))
    glances = GlancesClient(client, secrets=lambda _name: SecretStr("wrong"))

    sample = await glances.sample(make_host(password_env="PW"))

    assert sample.error == "Glances rechaza la contraseña (HTTP 401)"


async def test_something_that_is_not_glances(
    respx_mock: respx.MockRouter, client: httpx.AsyncClient
) -> None:
    respx_mock.get(url__regex=r".*/api/\d/cpu").mock(return_value=httpx.Response(404))

    sample = await GlancesClient(client).sample(make_host())

    assert sample.error == "No parece Glances: no responde /api/4, /api/5 ni /api/3"


async def test_host_turned_off(respx_mock: respx.MockRouter, client: httpx.AsyncClient) -> None:
    respx_mock.get(url__startswith=GLANCES_URL).mock(side_effect=httpx.ConnectError("refused"))

    sample = await GlancesClient(client).sample(make_host())

    assert sample.error == "No responde: el equipo está apagado o Glances no está en marcha"


async def test_a_slow_host_is_cut_off(
    respx_mock: respx.MockRouter, client: httpx.AsyncClient
) -> None:
    async def slow(_request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(5)
        return httpx.Response(200, json={})

    respx_mock.get(url__startswith=GLANCES_URL).mock(side_effect=slow)

    async with asyncio.timeout(2):
        sample = await GlancesClient(client).sample(make_host(timeout_seconds=0.2))

    assert sample.error == "Sin respuesta en 0.2 s"


async def test_upgraded_glances_is_detected_again(
    respx_mock: respx.MockRouter, client: httpx.AsyncClient
) -> None:
    mock_glances(respx_mock)
    glances = GlancesClient(client)
    assert (await glances.sample(make_host())).reachable

    respx_mock.get(f"{GLANCES_URL}/api/4/cpu").mock(return_value=httpx.Response(404))
    mock_glances(respx_mock, version=5)

    assert not (await glances.sample(make_host())).reachable  # the cached v4 is gone
    assert (await glances.sample(make_host())).reachable  # and v5 is found
