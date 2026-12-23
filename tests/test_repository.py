"""SQLite repository tests (in-memory database unless the file itself is under test)."""

import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from tests.factories import T0, make_host_sample, make_result
from uptime_monitor.domain.hosts import HostAlertRecord
from uptime_monitor.storage.repository import MIGRATIONS, SQLiteRepository

HOUR = timedelta(hours=1)
DAY = timedelta(days=1)


def test_file_database_uses_wal_and_migrates_once(tmp_path: Path) -> None:
    path = tmp_path / "nested" / "uptime.db"

    first = SQLiteRepository(path)
    first.save_check(make_result())
    assert first.journal_mode == "wal"
    assert first.schema_version == len(MIGRATIONS)
    first.close()

    reopened = SQLiteRepository(path)  # migrations are idempotent
    assert reopened.schema_version == len(MIGRATIONS)
    assert reopened.last_check("api") is not None
    reopened.close()


def test_in_memory_database_is_migrated(repository: SQLiteRepository) -> None:
    assert repository.schema_version == len(MIGRATIONS)
    assert repository.ping()


def test_ping_fails_once_closed() -> None:
    repository = SQLiteRepository(":memory:")
    repository.close()

    assert repository.ping() is False


def test_check_roundtrip(repository: SQLiteRepository) -> None:
    expires = T0 + 30 * DAY
    repository.save_check(make_result(at=T0 - HOUR))
    latest = make_result(success=False, at=T0, status_code=500, ssl_expires_at=expires)
    repository.save_check(latest)

    assert repository.last_check("api") == latest
    assert repository.last_check("unknown") is None
    assert repository.latest_ssl_expiry("api") == expires


def test_naive_datetimes_are_rejected(repository: SQLiteRepository) -> None:
    with pytest.raises(ValueError, match="naive"):
        repository.save_check(make_result(at=datetime(2026, 1, 1)))  # noqa: DTZ001


def test_uptime_windows(repository: SQLiteRepository) -> None:
    for at, success in [
        (T0 - HOUR, True),
        (T0 - 2 * HOUR, False),
        (T0 - 3 * DAY, True),
        (T0 - 20 * DAY, False),
    ]:
        repository.save_check(make_result(at=at, success=success))

    assert repository.uptime_percent("api", T0 - DAY) == 50.0
    assert repository.uptime_percent("api", T0 - 7 * DAY) == pytest.approx(66.667)
    assert repository.uptime_percent("api", T0 - 30 * DAY) == 50.0
    assert repository.uptime_percent("other", T0 - DAY) is None


def test_latency_mean_and_p95_only_count_successful_checks(
    repository: SQLiteRepository,
) -> None:
    for latency in range(1, 101):
        repository.save_check(make_result(at=T0 - timedelta(minutes=latency), latency_ms=latency))
    repository.save_check(make_result(success=False, at=T0, latency_ms=9_999))

    stats = repository.latency_stats("api", T0 - DAY)

    assert stats.samples == 100
    assert stats.avg_ms == 50.5
    assert stats.p95_ms == 95


def test_latency_without_data(repository: SQLiteRepository) -> None:
    stats = repository.latency_stats("api", T0 - DAY)

    assert (stats.avg_ms, stats.p95_ms, stats.samples) == (None, None, 0)


def test_recent_latencies_oldest_first_with_gaps_for_failures(
    repository: SQLiteRepository,
) -> None:
    for minutes, success, latency in [(4, True, 100.0), (3, False, 900.0), (2, True, 80.0)]:
        repository.save_check(
            make_result(at=T0 - timedelta(minutes=minutes), success=success, latency_ms=latency)
        )

    assert repository.recent_latencies("api", limit=2) == (None, 80.0)
    assert repository.recent_latencies("api") == (100.0, None, 80.0)
    assert repository.recent_latencies("other") == ()


def test_hourly_uptime_buckets(repository: SQLiteRepository) -> None:
    repository.save_check(make_result(at=T0 - timedelta(hours=23, minutes=30)))
    repository.save_check(make_result(at=T0 - timedelta(minutes=30)))
    repository.save_check(make_result(at=T0 - timedelta(minutes=20), success=False))
    repository.save_check(make_result(at=T0 - 2 * DAY))  # outside the window

    buckets = repository.hourly_uptime("api", T0, hours=24)

    assert len(buckets) == 24
    assert buckets[0] == 100.0
    assert buckets[-1] == 50.0
    assert buckets[1:-1] == (None,) * 22


def test_incident_lifecycle(repository: SQLiteRepository) -> None:
    opened = repository.open_incident("api", T0, "HTTP 503")
    again = repository.open_incident("api", T0 + HOUR, "still down")

    assert again == opened  # idempotent while open
    assert opened.is_open
    assert repository.open_incidents() == [opened]

    closed = repository.close_incident("api", T0 + 2 * HOUR)

    assert closed is not None
    assert closed.ended_at == T0 + 2 * HOUR
    assert closed.duration(T0 + 10 * HOUR) == 2 * HOUR
    assert repository.open_incidents() == []
    assert repository.close_incident("api", T0 + 3 * HOUR) is None


def test_recent_incidents_newest_first(repository: SQLiteRepository) -> None:
    repository.open_incident("api", T0, "first")
    repository.close_incident("api", T0 + HOUR)
    repository.open_incident("api", T0 + 2 * HOUR, "second")
    repository.open_incident("web", T0 + 3 * HOUR, "third")

    reasons = [incident.reason for incident in repository.recent_incidents(limit=2)]

    assert reasons == ["third", "second"]


def test_ssl_alert_history_is_upserted(repository: SQLiteRepository) -> None:
    repository.record_ssl_alert("api", T0)
    repository.record_ssl_alert("api", T0 + DAY)

    assert repository.ssl_alerts() == {"api": T0 + DAY}


def test_delete_service_data_only_touches_that_service(repository: SQLiteRepository) -> None:
    repository.save_check(make_result(service_name="api", at=T0))
    repository.save_check(make_result(service_name="web", at=T0))
    repository.open_incident("api", T0, "HTTP 503")
    repository.open_incident("web", T0, "HTTP 500")
    repository.record_ssl_alert("api", T0)

    assert repository.delete_service_data("api") == 3

    assert repository.last_check("api") is None
    assert [i.service_name for i in repository.open_incidents()] == ["web"]
    assert repository.ssl_alerts() == {}
    assert repository.last_check("web") is not None


def test_purge_applies_retention(repository: SQLiteRepository) -> None:
    cutoff = T0 - 30 * DAY
    repository.save_check(make_result(at=cutoff - HOUR))
    repository.save_check(make_result(at=T0))
    repository.open_incident("api", cutoff - 2 * DAY, "old")
    repository.close_incident("api", cutoff - DAY)
    repository.open_incident("web", cutoff - 5 * DAY, "still open")  # never purged while open
    repository.record_ssl_alert("api", T0)
    repository.record_ssl_alert("removed-service", T0)

    deleted = repository.purge_before(cutoff, active_services=["api", "web"])

    assert deleted == 3
    assert repository.uptime_percent("api", cutoff - DAY) == 100.0
    assert [incident.service_name for incident in repository.recent_incidents()] == ["web"]
    assert set(repository.ssl_alerts()) == {"api"}


# ---------------------------------------------------------------------------- hosts


def test_a_version_1_database_is_upgraded_in_place(tmp_path: Path) -> None:
    path = tmp_path / "uptime.db"
    with sqlite3.connect(path) as conn:  # what uptime-monitor 0.1 left on disk
        conn.executescript(MIGRATIONS[0])
        conn.execute("PRAGMA user_version = 1")
        conn.execute(
            "INSERT INTO checks (service_name, url, created_at, success) VALUES ('api', 'x', ?, 1)",
            (T0.timestamp(),),
        )
    conn.close()

    repository = SQLiteRepository(path)

    assert repository.schema_version == len(MIGRATIONS) == 2
    assert repository.last_check("api") is not None
    repository.save_host_sample(make_host_sample())
    assert repository.last_host_sample("zimablade") == make_host_sample()
    repository.close()


def test_host_samples_round_trip(repository: SQLiteRepository) -> None:
    good = make_host_sample()
    failed = make_host_sample(reachable=False, sampled_at=T0 + HOUR, error="No responde")
    repository.save_host_sample(good)
    repository.save_host_sample(failed)

    assert repository.last_host_sample("zimablade") == failed
    assert repository.last_host_sample("zimablade", reachable_only=True) == good
    assert repository.last_host_sample("other") is None
    assert repository.host_availability("zimablade", T0 - HOUR) == 50.0
    assert repository.host_availability("other", T0) is None


def test_host_history_averages_each_slot(repository: SQLiteRepository) -> None:
    now = T0 + DAY
    for minutes, value in ((5, 10.0), (20, 30.0), (24 * 60 - 10, 80.0)):
        repository.save_host_sample(
            make_host_sample(sampled_at=T0 + timedelta(minutes=minutes), cpu_percent=value)
        )
    repository.save_host_sample(make_host_sample(sampled_at=T0 - HOUR, cpu_percent=99.0))
    repository.save_host_sample(make_host_sample(reachable=False, sampled_at=T0 + HOUR))

    cpu, memory = repository.host_history("zimablade", now, hours=24, points=48)

    assert len(cpu) == len(memory) == 48
    assert cpu[0] == 20.0  # mean of the two samples in the first half hour
    assert cpu[-1] == 80.0
    assert cpu[1:-1] == (None,) * 46
    assert memory[0] == 37.5


def test_host_alerts_are_kept_until_closed(repository: SQLiteRepository) -> None:
    first = HostAlertRecord("zimablade", "disk:/", T0, "Disco / al 95 %")
    repository.open_host_alert(first)
    repository.open_host_alert(HostAlertRecord("zimablade", "disk:/", T0 + HOUR, "again"))
    repository.open_host_alert(HostAlertRecord("nas", "cpu", T0 + HOUR, "CPU al 99 %"))

    assert repository.host_alerts("zimablade") == [first]
    assert [record.host_name for record in repository.host_alerts()] == ["zimablade", "nas"]

    repository.close_host_alert("zimablade", "disk:/")
    assert repository.host_alerts("zimablade") == []


def test_purge_host_data(repository: SQLiteRepository) -> None:
    cutoff = T0 - 7 * DAY
    repository.save_host_sample(make_host_sample(sampled_at=cutoff - HOUR))
    repository.save_host_sample(make_host_sample(sampled_at=T0))
    repository.save_host_sample(make_host_sample(host_name="old-nas", sampled_at=T0))
    repository.open_host_alert(HostAlertRecord("old-nas", "cpu", T0))
    repository.open_host_alert(HostAlertRecord("zimablade", "cpu", cutoff - DAY))

    deleted = repository.purge_host_data(cutoff, active_hosts=["zimablade"])

    assert deleted == 3
    assert repository.host_availability("zimablade", cutoff - DAY) == 100.0
    assert repository.last_host_sample("old-nas") is None
    assert [record.host_name for record in repository.host_alerts()] == ["zimablade"]
