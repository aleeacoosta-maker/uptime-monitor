"""SQLite repository.

* WAL journal: readers (API, ``status`` CLI) never block the writer (the monitor).
* Schema migrations are versioned with ``PRAGMA user_version`` and applied on open.
* Timestamps are stored as UNIX epoch seconds (``REAL``, UTC): compact, index friendly and
  trivial to compare.
* One connection guarded by a lock. The API calls it from FastAPI's threadpool and the monitor
  through :func:`asyncio.to_thread`, so the event loop is never blocked by disk I/O.
* Every statement is a static string with ``?`` placeholders: no SQL is built from data.
"""

import json
import math
import sqlite3
import threading
from collections.abc import Iterable
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path

from uptime_monitor.domain.hosts import DiskUsage, HostAlertRecord, HostSample
from uptime_monitor.domain.models import CheckResult, Incident, LatencyStats

IN_MEMORY = ":memory:"

MIGRATIONS: tuple[str, ...] = (
    # v1: initial schema
    """
    CREATE TABLE IF NOT EXISTS checks (
        id              INTEGER PRIMARY KEY AUTOINCREMENT,
        service_name    TEXT    NOT NULL,
        url             TEXT    NOT NULL,
        created_at      REAL    NOT NULL,
        success         INTEGER NOT NULL CHECK (success IN (0, 1)),
        status_code     INTEGER,
        latency_ms      REAL,
        error           TEXT,
        ssl_expires_at  REAL,
        attempts        INTEGER NOT NULL DEFAULT 1
    );
    CREATE INDEX IF NOT EXISTS idx_checks_created_at ON checks (created_at);
    CREATE INDEX IF NOT EXISTS idx_checks_service_created
        ON checks (service_name, created_at);

    CREATE TABLE IF NOT EXISTS incidents (
        id            INTEGER PRIMARY KEY AUTOINCREMENT,
        service_name  TEXT NOT NULL,
        started_at    REAL NOT NULL,
        ended_at      REAL,
        reason        TEXT,
        created_at    REAL NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_incidents_service_name ON incidents (service_name);
    CREATE INDEX IF NOT EXISTS idx_incidents_created_at ON incidents (created_at);
    CREATE UNIQUE INDEX IF NOT EXISTS uq_incidents_one_open_per_service
        ON incidents (service_name) WHERE ended_at IS NULL;

    CREATE TABLE IF NOT EXISTS ssl_alerts (
        service_name  TEXT PRIMARY KEY,
        alerted_at    REAL NOT NULL
    );
    """,
    # v2: hosts (resources read from Glances)
    """
    CREATE TABLE IF NOT EXISTS host_samples (
        id                  INTEGER PRIMARY KEY AUTOINCREMENT,
        host_name           TEXT    NOT NULL,
        created_at          REAL    NOT NULL,
        reachable           INTEGER NOT NULL CHECK (reachable IN (0, 1)),
        error               TEXT,
        latency_ms          REAL,
        hostname            TEXT,
        os_name             TEXT,
        uptime_seconds      REAL,
        cpu_percent         REAL,
        cpu_cores           INTEGER,
        load_1m             REAL,
        memory_percent      REAL,
        memory_used_bytes   INTEGER,
        memory_total_bytes  INTEGER,
        temperature_c       REAL,
        temperature_label   TEXT,
        disks               TEXT    NOT NULL DEFAULT '[]'
    );
    CREATE INDEX IF NOT EXISTS idx_host_samples_host_created
        ON host_samples (host_name, created_at);
    CREATE INDEX IF NOT EXISTS idx_host_samples_created_at ON host_samples (created_at);

    CREATE TABLE IF NOT EXISTS host_alerts (
        host_name   TEXT NOT NULL,
        alert_key   TEXT NOT NULL,
        started_at  REAL NOT NULL,
        reason      TEXT,
        PRIMARY KEY (host_name, alert_key)
    );
    """,
)

_HOST_SAMPLE_COLUMNS = (
    "host_name, created_at, reachable, error, latency_ms, hostname, os_name, uptime_seconds, "
    "cpu_percent, cpu_cores, load_1m, memory_percent, memory_used_bytes, memory_total_bytes, "
    "temperature_c, temperature_label, disks"
)


def _ts(value: datetime) -> float:
    if value.tzinfo is None:
        raise ValueError("naive datetimes are not allowed; use UTC-aware datetimes")
    return value.timestamp()


def _dt(value: float) -> datetime:
    return datetime.fromtimestamp(value, UTC)


def _dt_or_none(value: float | None) -> datetime | None:
    return None if value is None else _dt(value)


def _row_to_check(row: sqlite3.Row) -> CheckResult:
    return CheckResult(
        service_name=row["service_name"],
        url=row["url"],
        success=bool(row["success"]),
        checked_at=_dt(row["created_at"]),
        status_code=row["status_code"],
        latency_ms=row["latency_ms"],
        error=row["error"],
        ssl_expires_at=_dt_or_none(row["ssl_expires_at"]),
        attempts=row["attempts"],
    )


def _disks_to_json(disks: Iterable[DiskUsage]) -> str:
    return json.dumps([asdict(disk) for disk in disks], separators=(",", ":"))


def _disks_from_json(text: str) -> tuple[DiskUsage, ...]:
    try:
        items = json.loads(text)
        return tuple(DiskUsage(**item) for item in items)
    except (ValueError, TypeError):
        return ()


def _row_to_host_sample(row: sqlite3.Row) -> HostSample:
    return HostSample(
        host_name=row["host_name"],
        sampled_at=_dt(row["created_at"]),
        reachable=bool(row["reachable"]),
        error=row["error"],
        latency_ms=row["latency_ms"],
        hostname=row["hostname"],
        os_name=row["os_name"],
        uptime_seconds=row["uptime_seconds"],
        cpu_percent=row["cpu_percent"],
        cpu_cores=row["cpu_cores"],
        load_1m=row["load_1m"],
        memory_percent=row["memory_percent"],
        memory_used_bytes=row["memory_used_bytes"],
        memory_total_bytes=row["memory_total_bytes"],
        temperature_c=row["temperature_c"],
        temperature_label=row["temperature_label"],
        disks=_disks_from_json(row["disks"]),
    )


def _row_to_incident(row: sqlite3.Row) -> Incident:
    return Incident(
        id=row["id"],
        service_name=row["service_name"],
        started_at=_dt(row["started_at"]),
        ended_at=_dt_or_none(row["ended_at"]),
        reason=row["reason"],
    )


class SQLiteRepository:
    """Stores checks, incidents and SSL alert history; computes uptime and latency stats."""

    def __init__(self, path: Path | str) -> None:
        location = str(path)
        if location != IN_MEMORY:
            Path(location).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(location, check_same_thread=False, timeout=10.0)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._migrate()

    # ------------------------------------------------------------------ lifecycle

    def _migrate(self) -> None:
        with self._lock:
            current = self._conn.execute("PRAGMA user_version").fetchone()[0]
            for version, script in enumerate(MIGRATIONS[current:], start=current + 1):
                self._conn.executescript(
                    f"BEGIN;\n{script}\nPRAGMA user_version = {version};\nCOMMIT;"
                )

    @property
    def schema_version(self) -> int:
        with self._lock:
            return int(self._conn.execute("PRAGMA user_version").fetchone()[0])

    @property
    def journal_mode(self) -> str:
        with self._lock:
            return str(self._conn.execute("PRAGMA journal_mode").fetchone()[0])

    def ping(self) -> bool:
        """``True`` when the database answers a trivial query."""
        try:
            with self._lock:
                self._conn.execute("SELECT 1").fetchone()
        except sqlite3.Error:
            return False
        return True

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ------------------------------------------------------------------ checks

    def save_check(self, result: CheckResult) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO checks (service_name, url, created_at, success, status_code, "
                "latency_ms, error, ssl_expires_at, attempts) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    result.service_name,
                    result.url,
                    _ts(result.checked_at),
                    int(result.success),
                    result.status_code,
                    result.latency_ms,
                    result.error,
                    None if result.ssl_expires_at is None else _ts(result.ssl_expires_at),
                    result.attempts,
                ),
            )

    def last_check(self, service_name: str) -> CheckResult | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT service_name, url, created_at, success, status_code, latency_ms, "
                "error, ssl_expires_at, attempts FROM checks "
                "WHERE service_name = ? ORDER BY created_at DESC LIMIT 1",
                (service_name,),
            ).fetchone()
        return None if row is None else _row_to_check(row)

    def latest_ssl_expiry(self, service_name: str) -> datetime | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT ssl_expires_at FROM checks "
                "WHERE service_name = ? AND ssl_expires_at IS NOT NULL "
                "ORDER BY created_at DESC LIMIT 1",
                (service_name,),
            ).fetchone()
        return None if row is None else _dt(row["ssl_expires_at"])

    def uptime_percent(self, service_name: str, since: datetime) -> float | None:
        """Percentage of successful checks since ``since``; ``None`` without data."""
        with self._lock:
            total, ok = self._conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(success), 0) FROM checks "
                "WHERE service_name = ? AND created_at >= ?",
                (service_name, _ts(since)),
            ).fetchone()
        return None if total == 0 else round(100.0 * ok / total, 3)

    def latency_stats(self, service_name: str, since: datetime) -> LatencyStats:
        """Mean and p95 (nearest-rank) latency of successful checks since ``since``."""
        params = (service_name, _ts(since))
        with self._lock:
            count, avg = self._conn.execute(
                "SELECT COUNT(latency_ms), AVG(latency_ms) FROM checks "
                "WHERE service_name = ? AND created_at >= ? AND success = 1",
                params,
            ).fetchone()
            if count == 0:
                return LatencyStats(avg_ms=None, p95_ms=None, samples=0)
            (p95,) = self._conn.execute(
                "SELECT latency_ms FROM checks "
                "WHERE service_name = ? AND created_at >= ? AND success = 1 "
                "AND latency_ms IS NOT NULL ORDER BY latency_ms LIMIT 1 OFFSET ?",
                (*params, math.ceil(0.95 * count) - 1),
            ).fetchone()
        return LatencyStats(avg_ms=round(avg, 2), p95_ms=round(p95, 2), samples=count)

    def recent_latencies(self, service_name: str, limit: int = 40) -> tuple[float | None, ...]:
        """Latency of the last ``limit`` checks, oldest first (``None`` = failed check)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT success, latency_ms FROM checks WHERE service_name = ? "
                "ORDER BY created_at DESC LIMIT ?",
                (service_name, limit),
            ).fetchall()
        return tuple(row["latency_ms"] if row["success"] else None for row in reversed(rows))

    def hourly_uptime(
        self, service_name: str, now: datetime, hours: int = 24
    ) -> tuple[float | None, ...]:
        """Uptime % per hour for the last ``hours`` hours, oldest first (``None`` = no data)."""
        start = _ts(now - timedelta(hours=hours))
        with self._lock:
            rows = self._conn.execute(
                "SELECT CAST((created_at - ?) / 3600 AS INTEGER) AS bucket, "
                "100.0 * SUM(success) / COUNT(*) AS pct FROM checks "
                "WHERE service_name = ? AND created_at >= ? AND created_at <= ? "
                "GROUP BY bucket",
                (start, service_name, start, _ts(now)),
            ).fetchall()
        buckets: list[float | None] = [None] * hours
        for row in rows:
            buckets[min(int(row["bucket"]), hours - 1)] = round(row["pct"], 2)
        return tuple(buckets)

    # ------------------------------------------------------------------ incidents

    def open_incident(
        self, service_name: str, started_at: datetime, reason: str | None
    ) -> Incident:
        """Open an incident; idempotent while one is already open for the service."""
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT id, service_name, started_at, ended_at, reason FROM incidents "
                "WHERE service_name = ? AND ended_at IS NULL",
                (service_name,),
            ).fetchone()
            if row is not None:
                return _row_to_incident(row)
            # fetchall() steps the RETURNING statement to completion before the commit.
            (inserted,) = self._conn.execute(
                "INSERT INTO incidents (service_name, started_at, reason, created_at) "
                "VALUES (?, ?, ?, ?) RETURNING id, service_name, started_at, ended_at, reason",
                (service_name, _ts(started_at), reason, _ts(started_at)),
            ).fetchall()
        return _row_to_incident(inserted)

    def close_incident(self, service_name: str, ended_at: datetime) -> Incident | None:
        """Close the open incident of ``service_name``, if any, and return it."""
        with self._lock, self._conn:
            rows = self._conn.execute(
                "UPDATE incidents SET ended_at = ? WHERE service_name = ? AND ended_at IS NULL "
                "RETURNING id, service_name, started_at, ended_at, reason",
                (_ts(ended_at), service_name),
            ).fetchall()
        return _row_to_incident(rows[0]) if rows else None

    def open_incidents(self) -> list[Incident]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, service_name, started_at, ended_at, reason FROM incidents "
                "WHERE ended_at IS NULL ORDER BY started_at"
            ).fetchall()
        return [_row_to_incident(row) for row in rows]

    def recent_incidents(self, limit: int = 20) -> list[Incident]:
        """Most recent incidents first; open ones included."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, service_name, started_at, ended_at, reason FROM incidents "
                "ORDER BY started_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [_row_to_incident(row) for row in rows]

    # ------------------------------------------------------------------ SSL alerts

    def record_ssl_alert(self, service_name: str, alerted_at: datetime) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO ssl_alerts (service_name, alerted_at) VALUES (?, ?) "
                "ON CONFLICT (service_name) DO UPDATE SET alerted_at = excluded.alerted_at",
                (service_name, _ts(alerted_at)),
            )

    def ssl_alerts(self) -> dict[str, datetime]:
        with self._lock:
            rows = self._conn.execute("SELECT service_name, alerted_at FROM ssl_alerts").fetchall()
        return {row["service_name"]: _dt(row["alerted_at"]) for row in rows}

    # ------------------------------------------------------------------ hosts

    def save_host_sample(self, sample: HostSample) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                f"INSERT INTO host_samples ({_HOST_SAMPLE_COLUMNS}) "  # noqa: S608 - constant
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    sample.host_name,
                    _ts(sample.sampled_at),
                    int(sample.reachable),
                    sample.error,
                    sample.latency_ms,
                    sample.hostname,
                    sample.os_name,
                    sample.uptime_seconds,
                    sample.cpu_percent,
                    sample.cpu_cores,
                    sample.load_1m,
                    sample.memory_percent,
                    sample.memory_used_bytes,
                    sample.memory_total_bytes,
                    sample.temperature_c,
                    sample.temperature_label,
                    _disks_to_json(sample.disks),
                ),
            )

    def last_host_sample(
        self, host_name: str, *, reachable_only: bool = False
    ) -> HostSample | None:
        """Latest sample of a host; with ``reachable_only``, the latest one with data."""
        with self._lock:
            row = self._conn.execute(
                f"SELECT {_HOST_SAMPLE_COLUMNS} FROM host_samples "  # noqa: S608 - constant
                "WHERE host_name = ? AND reachable >= ? ORDER BY created_at DESC LIMIT 1",
                (host_name, int(reachable_only)),
            ).fetchone()
        return None if row is None else _row_to_host_sample(row)

    def host_availability(self, host_name: str, since: datetime) -> float | None:
        """Percentage of samples with data since ``since``; ``None`` without samples."""
        with self._lock:
            total, ok = self._conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(reachable), 0) FROM host_samples "
                "WHERE host_name = ? AND created_at >= ?",
                (host_name, _ts(since)),
            ).fetchone()
        return None if total == 0 else round(100.0 * ok / total, 3)

    def host_history(
        self, host_name: str, now: datetime, *, hours: int = 24, points: int = 48
    ) -> tuple[tuple[float | None, ...], tuple[float | None, ...]]:
        """Mean CPU % and RAM % in ``points`` equal slots over the last ``hours``, oldest first."""
        span = hours * 3_600
        start = _ts(now) - span
        with self._lock:
            rows = self._conn.execute(
                "SELECT CAST((created_at - ?) * ? / ? AS INTEGER) AS slot, "
                "AVG(cpu_percent) AS cpu, AVG(memory_percent) AS memory FROM host_samples "
                "WHERE host_name = ? AND reachable = 1 AND created_at >= ? AND created_at <= ? "
                "GROUP BY slot",
                (start, points, span, host_name, start, _ts(now)),
            ).fetchall()
        cpu: list[float | None] = [None] * points
        memory: list[float | None] = [None] * points
        for row in rows:
            slot = min(int(row["slot"]), points - 1)
            cpu[slot] = None if row["cpu"] is None else round(row["cpu"], 1)
            memory[slot] = None if row["memory"] is None else round(row["memory"], 1)
        return tuple(cpu), tuple(memory)

    def open_host_alert(self, record: HostAlertRecord) -> None:
        """Mark an alert as active; idempotent (the first start time is kept)."""
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO host_alerts (host_name, alert_key, started_at, reason) "
                "VALUES (?, ?, ?, ?) ON CONFLICT (host_name, alert_key) DO NOTHING",
                (record.host_name, record.key, _ts(record.started_at), record.reason),
            )

    def close_host_alert(self, host_name: str, key: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "DELETE FROM host_alerts WHERE host_name = ? AND alert_key = ?", (host_name, key)
            )

    def host_alerts(self, host_name: str | None = None) -> list[HostAlertRecord]:
        """Active alerts (of one host, or of all), oldest first."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT host_name, alert_key, started_at, reason FROM host_alerts "
                "WHERE ? IS NULL OR host_name = ? ORDER BY started_at, alert_key",
                (host_name, host_name),
            ).fetchall()
        return [
            HostAlertRecord(
                host_name=row["host_name"],
                key=row["alert_key"],
                started_at=_dt(row["started_at"]),
                reason=row["reason"],
            )
            for row in rows
        ]

    def purge_host_data(self, cutoff: datetime, active_hosts: Iterable[str]) -> int:
        """Delete host samples older than ``cutoff`` and all data of hosts no longer configured."""
        keep = set(active_hosts)
        with self._lock, self._conn:
            deleted = self._conn.execute(
                "DELETE FROM host_samples WHERE created_at < ?", (_ts(cutoff),)
            ).rowcount
            stale = [
                (row["host_name"],)
                for row in self._conn.execute(
                    "SELECT DISTINCT host_name FROM host_alerts "
                    "UNION SELECT DISTINCT host_name FROM host_samples"
                )
                if row["host_name"] not in keep
            ]
            for statement in (
                "DELETE FROM host_alerts WHERE host_name = ?",
                "DELETE FROM host_samples WHERE host_name = ?",
            ):
                if stale:
                    deleted += self._conn.executemany(statement, stale).rowcount
        return deleted

    # ------------------------------------------------------------------ retention

    def delete_service_data(self, service_name: str) -> int:
        """Delete every check, incident and SSL alert of ``service_name``; returns the rows."""
        with self._lock, self._conn:
            deleted = self._conn.execute(
                "DELETE FROM checks WHERE service_name = ?", (service_name,)
            ).rowcount
            deleted += self._conn.execute(
                "DELETE FROM incidents WHERE service_name = ?", (service_name,)
            ).rowcount
            deleted += self._conn.execute(
                "DELETE FROM ssl_alerts WHERE service_name = ?", (service_name,)
            ).rowcount
        return deleted

    def purge_before(self, cutoff: datetime, active_services: Iterable[str]) -> int:
        """Delete data older than ``cutoff``; returns the number of rows deleted.

        Removes checks and closed incidents older than the cutoff, plus the SSL alert history
        of services that are no longer configured.
        """
        cutoff_ts = _ts(cutoff)
        keep = set(active_services)
        with self._lock, self._conn:
            deleted = self._conn.execute(
                "DELETE FROM checks WHERE created_at < ?", (cutoff_ts,)
            ).rowcount
            deleted += self._conn.execute(
                "DELETE FROM incidents WHERE ended_at IS NOT NULL AND ended_at < ?",
                (cutoff_ts,),
            ).rowcount
            stale = [
                (row["service_name"],)
                for row in self._conn.execute("SELECT service_name FROM ssl_alerts")
                if row["service_name"] not in keep
            ]
            if stale:
                deleted += self._conn.executemany(
                    "DELETE FROM ssl_alerts WHERE service_name = ?", stale
                ).rowcount
        return deleted
