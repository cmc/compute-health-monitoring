"""SQLite store: schema, writes, downsampled reads, rollups and retention.

The collector and the periodic jobs (rollup, retention, baselines) run on one
asyncio event loop and own a single writer connection. The API never touches
that connection: every read method opens its own read-only connection, and
``reader()`` gives the API layering the same thing for ad-hoc queries.

Timestamps are integer unix seconds (UTC). One raw sample is written per
sensor per 15 s poll; ``rollup_1m`` holds minute min/avg/max aggregates.
"""

from __future__ import annotations

import math
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Iterable, Iterator

from .parsers import GpuInfo, Reading, Unreachable

RAW_PERIOD_S = 15
ROLLUP_PERIOD_S = 60
RAW_WINDOW_S = 12 * 3600

TEMP_KINDS = ("gpu_core", "gpu_memjct", "cpu_temp", "board_temp")
TEMP_THRESHOLD = 80.0
FAN_THRESHOLD = 2400.0

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sensors (
    id INTEGER PRIMARY KEY,
    host TEXT NOT NULL,
    key TEXT NOT NULL,
    kind TEXT NOT NULL,
    label TEXT NOT NULL,
    unit TEXT NOT NULL,
    gpu_index INTEGER,
    first_seen INTEGER NOT NULL,
    last_seen INTEGER NOT NULL,
    present INTEGER NOT NULL DEFAULT 0,
    UNIQUE(host, key)
);

CREATE TABLE IF NOT EXISTS readings (
    sensor_id INTEGER NOT NULL,
    ts INTEGER NOT NULL,
    value REAL NOT NULL,
    bucket TEXT,
    PRIMARY KEY (sensor_id, ts)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS rollup_1m (
    sensor_id INTEGER NOT NULL,
    ts INTEGER NOT NULL,
    vmin REAL NOT NULL,
    vavg REAL NOT NULL,
    vmax REAL NOT NULL,
    PRIMARY KEY (sensor_id, ts)
) WITHOUT ROWID;

-- rollup() and retention() filter on a bare ``ts``. Without these indexes
-- they full-scan the WITHOUT ROWID tables every 60 s while holding the writer
-- lock; per-sensor reads still use the primary key.
CREATE INDEX IF NOT EXISTS readings_ts ON readings(ts);
CREATE INDEX IF NOT EXISTS rollup_1m_ts ON rollup_1m(ts);

CREATE TABLE IF NOT EXISTS workload (
    id INTEGER PRIMARY KEY,
    host TEXT NOT NULL,
    gpu_index INTEGER NOT NULL,
    label TEXT NOT NULL,
    pid INTEGER,
    cmd TEXT,
    start_ts INTEGER NOT NULL,
    end_ts INTEGER
);
CREATE INDEX IF NOT EXISTS workload_open
    ON workload(host, gpu_index, end_ts);

CREATE TABLE IF NOT EXISTS baselines (
    sensor_id INTEGER NOT NULL,
    bucket TEXT NOT NULL,
    n INTEGER NOT NULL,
    p50 REAL NOT NULL,
    p95 REAL NOT NULL,
    p05 REAL NOT NULL,
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (sensor_id, bucket)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    host TEXT NOT NULL,
    sensor_id INTEGER,
    rule TEXT NOT NULL,
    severity TEXT NOT NULL,
    message TEXT NOT NULL,
    start_ts INTEGER NOT NULL,
    end_ts INTEGER,
    last_value REAL,
    acked_at INTEGER
);
CREATE INDEX IF NOT EXISTS events_start ON events(start_ts);

CREATE TABLE IF NOT EXISTS polls (
    host TEXT NOT NULL,
    ts INTEGER NOT NULL,
    path TEXT NOT NULL,
    ok INTEGER NOT NULL,
    duration_ms INTEGER NOT NULL,
    error TEXT
);
CREATE INDEX IF NOT EXISTS polls_host_ts ON polls(host, ts);

CREATE TABLE IF NOT EXISTS unreachable (
    host TEXT NOT NULL,
    gpu_index INTEGER NOT NULL,
    bus_id TEXT NOT NULL,
    since_ts INTEGER NOT NULL,
    PRIMARY KEY (host, gpu_index)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS gpu_info (
    host TEXT NOT NULL,
    gpu_index INTEGER NOT NULL,
    uuid TEXT,
    name TEXT NOT NULL,
    pstate TEXT,
    power_limit_w REAL,
    vram_total_mib REAL,
    sm_clock_max_mhz REAL,
    throttle_mask INTEGER,
    pcie_gen INTEGER,
    pcie_width INTEGER,
    updated_ts INTEGER NOT NULL,
    PRIMARY KEY (host, gpu_index)
) WITHOUT ROWID;
"""

_EVENT_COLUMNS = (
    "id, host, sensor_id, rule, severity, message, "
    "start_ts, end_ts, last_value, acked_at"
)


class Store:
    """One database, one writer connection, read-only connections for readers."""

    def __init__(self, path: str):
        path = str(path) if path else ":memory:"
        self._memory = path == ":memory:"
        self._path = path
        # The collector (main loop) and the API's ack endpoint share the
        # writer connection; serialize their transactions.
        self._lock = threading.Lock()

        if self._memory:
            self._uri = f"file:thermal_{id(self)}?mode=memory&cache=shared"
            self._read_uri = self._uri
            self._conn = sqlite3.connect(
                self._uri, uri=True, check_same_thread=False, timeout=5
            )
        else:
            Path(path).resolve().parent.mkdir(parents=True, exist_ok=True)
            self._uri = path
            self._read_uri = Path(path).resolve().as_uri() + "?mode=ro"
            self._conn = sqlite3.connect(
                path, check_same_thread=False, timeout=5
            )

        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA busy_timeout=5000")
        # auto_vacuum must be set before the first table exists in the file.
        self._conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.executescript(_SCHEMA)
        self._conn.commit()
        # Databases created before uuid became nullable keep NOT NULL there;
        # they get "" for a missing uuid instead of NULL.
        self._gpu_uuid_nullable = not any(
            row["name"] == "uuid" and row["notnull"]
            for row in self._conn.execute("PRAGMA table_info(gpu_info)")
        )

    # ------------------------------------------------------------------
    # connections

    def reader(self) -> sqlite3.Connection:
        """Open a fresh connection (read-only for file databases)."""
        conn = sqlite3.connect(
            self._read_uri, uri=True, check_same_thread=False, timeout=5
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    @contextmanager
    def _read(self) -> Iterator[sqlite3.Connection]:
        conn = self.reader()
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def _write(self) -> Iterator[None]:
        """Serialize a write transaction on the shared writer connection."""
        with self._lock:
            with self._conn:
                yield

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> Store:
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    # ------------------------------------------------------------------
    # sensors and raw writes

    def _insert_sensor(self, host: str, reading: Reading, ts: int) -> int:
        row = self._conn.execute(
            """
            INSERT INTO sensors(host, key, kind, label, unit, gpu_index,
                                first_seen, last_seen)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(host, key) DO UPDATE SET
                kind = excluded.kind,
                label = excluded.label,
                unit = excluded.unit,
                gpu_index = excluded.gpu_index,
                last_seen = MAX(last_seen, excluded.last_seen)
            RETURNING id
            """,
            (
                host,
                reading.key,
                reading.kind,
                reading.label,
                reading.unit,
                reading.gpu_index,
                ts,
                ts,
            ),
        ).fetchone()
        return int(row[0])

    def upsert_sensor(self, host: str, reading: Reading, ts: int) -> int:
        """Create or refresh a sensor row and return its id."""
        with self._write():
            return self._insert_sensor(host, reading, ts)

    def write_readings(
        self,
        host: str,
        ts: int,
        readings: Iterable[Reading],
        buckets: dict[str, str] | None = None,
    ) -> None:
        """Store one poll's readings.

        A reading whose value is ``None`` (for example an ipmi fan that
        reports ``na``) still touches ``last_seen`` but inserts no sample.
        ``buckets`` is the collector's key -> idle/partial/full map; the
        store simply persists it, or NULL.
        """
        buckets = buckets or {}
        with self._write():
            for reading in readings:
                sensor_id = self._insert_sensor(host, reading, ts)
                if reading.value is None:
                    continue
                self._conn.execute(
                    "INSERT OR REPLACE INTO readings(sensor_id, ts, value, bucket) "
                    "VALUES (?, ?, ?, ?)",
                    (sensor_id, ts, reading.value, buckets.get(reading.key)),
                )
                if reading.kind == "fan_rpm":
                    if reading.value > 0:
                        self._conn.execute(
                            "UPDATE sensors SET present = 1 "
                            "WHERE id = ? AND present = 0",
                            (sensor_id,),
                        )
                else:
                    self._conn.execute(
                        "UPDATE sensors SET present = 1 "
                        "WHERE id = ? AND present = 0",
                        (sensor_id,),
                    )

    def record_poll(
        self,
        host: str,
        ts: int,
        path: str,
        ok: bool,
        duration_ms: int,
        error: str | None,
    ) -> None:
        with self._write():
            self._conn.execute(
                "INSERT INTO polls(host, ts, path, ok, duration_ms, error) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (host, ts, path, int(bool(ok)), int(duration_ms), error),
            )

    def polls_recent(self, host: str, n: int) -> list[dict]:
        """The host's most recent polls, newest first."""
        with self._read() as conn:
            rows = conn.execute(
                "SELECT host, ts, path, ok, duration_ms, error FROM polls "
                "WHERE host = ? ORDER BY ts DESC LIMIT ?",
                (host, int(n)),
            ).fetchall()
        return [
            {
                "host": row["host"],
                "ts": int(row["ts"]),
                "path": row["path"],
                "ok": bool(row["ok"]),
                "duration_ms": int(row["duration_ms"]),
                "error": row["error"],
            }
            for row in rows
        ]

    def sensor(self, sensor_id: int) -> dict | None:
        with self._read() as conn:
            row = conn.execute(
                "SELECT id, host, key, kind, label, unit, gpu_index, "
                "first_seen, last_seen, present FROM sensors WHERE id = ?",
                (int(sensor_id),),
            ).fetchone()
        if row is None:
            return None
        return {
            "id": int(row["id"]),
            "host": row["host"],
            "key": row["key"],
            "kind": row["kind"],
            "label": row["label"],
            "unit": row["unit"],
            "gpu_index": row["gpu_index"],
            "first_seen": int(row["first_seen"]),
            "last_seen": int(row["last_seen"]),
            "present": bool(row["present"]),
        }

    def latest(self) -> list[dict]:
        """One row per sensor with its newest sample (if any)."""
        with self._read() as conn:
            rows = conn.execute(
                """
                SELECT s.id, s.host, s.key, s.kind, s.label, s.unit,
                       s.gpu_index, s.present, r.value, r.ts, r.bucket
                FROM sensors s
                LEFT JOIN readings r
                    ON r.sensor_id = s.id
                   AND r.ts = (SELECT MAX(ts) FROM readings WHERE sensor_id = s.id)
                ORDER BY s.id
                """
            ).fetchall()
        return [
            {
                "id": int(row["id"]),
                "host": row["host"],
                "key": row["key"],
                "kind": row["kind"],
                "label": row["label"],
                "unit": row["unit"],
                "gpu_index": row["gpu_index"],
                "value": None if row["value"] is None else float(row["value"]),
                "ts": None if row["ts"] is None else int(row["ts"]),
                "bucket": row["bucket"],
                "present": bool(row["present"]),
            }
            for row in rows
        ]

    # ------------------------------------------------------------------
    # downsampled reads

    @staticmethod
    def _bucket_width(frm: int, to: int, points: int) -> int:
        span = to - frm
        if span <= 0:
            return 1
        if points <= 0:
            return span
        return max(1, math.ceil(span / points))

    @staticmethod
    def _source(frm: int, to: int) -> tuple[str, int]:
        if to - frm > RAW_WINDOW_S:
            return "rollup_1m", ROLLUP_PERIOD_S
        return "readings", RAW_PERIOD_S

    def series(
        self, ids: Iterable[int], frm: int, to: int, points: int
    ) -> dict[int, list[tuple[int, float, float, float]]]:
        """Per-sensor ``(bucket_start, min, max, avg)`` buckets."""
        sensor_ids = list(dict.fromkeys(int(sensor_id) for sensor_id in ids))
        if not sensor_ids:
            return {}

        frm, to = int(frm), int(to)
        result: dict[int, list[tuple[int, float, float, float]]] = {
            sensor_id: [] for sensor_id in sensor_ids
        }
        if to <= frm:
            return result

        table, _period = self._source(frm, to)
        width = self._bucket_width(frm, to, int(points))
        if table == "readings":
            vmin = vmax = vavg = "value"
        else:
            vmin, vmax, vavg = "vmin", "vmax", "vavg"

        placeholders = ",".join("?" for _ in sensor_ids)
        sql = f"""
            SELECT sensor_id,
                   ((ts - ?) / ?) * ? + ? AS b,
                   MIN({vmin}), MAX({vmax}), AVG({vavg})
            FROM {table}
            WHERE sensor_id IN ({placeholders}) AND ts >= ? AND ts < ?
            GROUP BY sensor_id, b
            ORDER BY sensor_id, b
        """
        params = [frm, width, width, frm, *sensor_ids, frm, to]
        with self._read() as conn:
            rows = conn.execute(sql, params).fetchall()
        for row in rows:
            result[int(row[0])].append(
                (
                    int(row[1]),
                    float(row[2]),
                    float(row[3]),
                    float(row[4]),
                )
            )
        return result

    @staticmethod
    def _summary_aggregate_sql(table: str, kind: str) -> str:
        """Aggregate query for one sensor; ``WHERE sensor_id = ?`` seeks the PK."""
        if table == "readings":
            vmin = vmax = vavg = vthreshold = "value"
        else:
            vmin, vmax, vavg = "vmin", "vmax", "vavg"
            vthreshold = "vmax"
        if kind in TEMP_KINDS:
            over_count = (
                f"SUM(CASE WHEN {vthreshold} > {TEMP_THRESHOLD} THEN 1 ELSE 0 END)"
            )
        elif kind == "fan_rpm":
            over_count = (
                f"SUM(CASE WHEN {vthreshold} > {FAN_THRESHOLD} THEN 1 ELSE 0 END)"
            )
        else:
            over_count = "0"
        return f"""
            SELECT COUNT(*) AS n,
                   MIN({vmin}) AS vmin,
                   AVG({vavg}) AS vavg,
                   MAX({vmax}) AS vmax,
                   {over_count} AS over_count
            FROM {table}
            WHERE sensor_id = ? AND ts >= ? AND ts < ?
        """

    @staticmethod
    def _summary_band_sql(table: str) -> str:
        """Per-bin MAX query for one sensor; seeks the (sensor_id, ts) PK."""
        vmax = "value" if table == "readings" else "vmax"
        return f"""
            SELECT ((ts - ?) / ?) * ? + ? AS b, MAX({vmax})
            FROM {table}
            WHERE sensor_id = ? AND ts >= ? AND ts < ?
            GROUP BY b
            ORDER BY b
        """

    def summary(self, frm: int, to: int, bins: int) -> list[dict]:
        """Per-sensor min/avg/max, time over threshold and the tile band.

        Every query is scoped to one sensor so the ``(sensor_id, ts)`` primary
        keys are range-seeked; a bare ``ts`` range would scan the whole table.
        The band is one MAX per bin. For a range longer than 12 h the source
        is the 1-minute rollup; an over-threshold minute counts when its
        ``vmax`` crossed the threshold, so short excursions are not lost.
        """
        frm, to, bins = int(frm), int(to), int(bins)
        if to <= frm or bins <= 0:
            return []

        table, period = self._source(frm, to)
        width = self._bucket_width(frm, to, bins)

        result: list[dict] = []
        with self._read() as conn:
            sensor_rows = conn.execute(
                "SELECT id, kind FROM sensors ORDER BY id"
            ).fetchall()
            band_sql = self._summary_band_sql(table)
            for sensor in sensor_rows:
                sensor_id = int(sensor["id"])
                aggregate = conn.execute(
                    self._summary_aggregate_sql(table, sensor["kind"]),
                    (sensor_id, frm, to),
                ).fetchone()
                if aggregate is None or int(aggregate["n"]) == 0:
                    continue

                band: list[float | None] = [None] * bins
                for row in conn.execute(
                    band_sql, (frm, width, width, frm, sensor_id, frm, to)
                ):
                    index = (int(row[0]) - frm) // width
                    if 0 <= index < bins:
                        band[index] = float(row[1])

                result.append(
                    {
                        "id": sensor_id,
                        "min": float(aggregate["vmin"]),
                        "avg": float(aggregate["vavg"]),
                        "max": float(aggregate["vmax"]),
                        "over_threshold_s": int(aggregate["over_count"]) * period,
                        "band": band,
                    }
                )
        return result

    # ------------------------------------------------------------------
    # workload intervals and unreachable cards

    def set_workloads(
        self,
        host: str,
        ts: int,
        labels: dict[int, str],
        unreachable: Iterable[int] = (),
    ) -> None:
        """Keep one open interval per GPU; close and reopen only on a change.

        GPUs listed in ``unreachable`` lose their open interval at ``ts``:
        the driver stopped reporting them (the gpu_unreachable case), so
        their workload is over. A GPU that is merely absent from ``labels``
        without being listed keeps its open interval, so a failed poll does
        not fragment the lane.
        """
        ts = int(ts)
        unreachable_set = {int(gpu_index) for gpu_index in unreachable}
        with self._write():
            open_rows = self._conn.execute(
                "SELECT id, gpu_index, label FROM workload "
                "WHERE host = ? AND end_ts IS NULL",
                (host,),
            ).fetchall()
            open_by_gpu = {int(row["gpu_index"]): row for row in open_rows}

            for gpu_index, label in labels.items():
                gpu_index = int(gpu_index)
                if gpu_index in unreachable_set:
                    continue
                current = open_by_gpu.get(gpu_index)
                if current is not None and current["label"] == label:
                    continue
                if current is not None:
                    self._conn.execute(
                        "UPDATE workload SET end_ts = ? WHERE id = ?",
                        (ts, int(current["id"])),
                    )
                self._conn.execute(
                    "INSERT INTO workload(host, gpu_index, label, start_ts) "
                    "VALUES (?, ?, ?, ?)",
                    (host, gpu_index, label, ts),
                )

            for gpu_index in unreachable_set:
                current = open_by_gpu.get(gpu_index)
                if current is not None:
                    self._conn.execute(
                        "UPDATE workload SET end_ts = ? WHERE id = ?",
                        (ts, int(current["id"])),
                    )

    def workloads(self, frm: int, to: int) -> list[dict]:
        with self._read() as conn:
            rows = conn.execute(
                """
                SELECT host, gpu_index, label, start_ts, end_ts
                FROM workload
                WHERE start_ts <= ? AND (end_ts IS NULL OR end_ts >= ?)
                ORDER BY host, gpu_index, start_ts
                """,
                (int(to), int(frm)),
            ).fetchall()
        return [
            {
                "host": row["host"],
                "gpu_index": int(row["gpu_index"]),
                "label": row["label"],
                "start_ts": int(row["start_ts"]),
                "end_ts": None if row["end_ts"] is None else int(row["end_ts"]),
            }
            for row in rows
        ]

    def set_unreachable(self, host: str, ts: int, items: Iterable[Unreachable]) -> None:
        """Replace the host's unreachable set; keep the first ``since_ts``."""
        items = list(items)
        with self._write():
            if items:
                placeholders = ",".join("?" for _ in items)
                self._conn.execute(
                    f"DELETE FROM unreachable WHERE host = ? "
                    f"AND gpu_index NOT IN ({placeholders})",
                    (host, *[int(item.index) for item in items]),
                )
            else:
                self._conn.execute(
                    "DELETE FROM unreachable WHERE host = ?", (host,)
                )
            for item in items:
                self._conn.execute(
                    """
                    INSERT INTO unreachable(host, gpu_index, bus_id, since_ts)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(host, gpu_index) DO UPDATE SET
                        bus_id = excluded.bus_id
                    """,
                    (host, int(item.index), item.bus_id, int(ts)),
                )

    def unreachable(self) -> list[dict]:
        with self._read() as conn:
            rows = conn.execute(
                "SELECT host, gpu_index, bus_id, since_ts FROM unreachable "
                "ORDER BY host, gpu_index"
            ).fetchall()
        return [
            {
                "host": row["host"],
                "gpu_index": int(row["gpu_index"]),
                "bus_id": row["bus_id"],
                "since_ts": int(row["since_ts"]),
            }
            for row in rows
        ]

    def set_gpu_info(self, host: str, ts: int, gpus: Iterable[GpuInfo]) -> None:
        """Upsert one row per GPU for this poll.

        A partial ``nvidia-smi`` run (a card off the bus) only refreshes the
        cards it reports; existing rows keep their last values and timestamp.
        """
        with self._write():
            for gpu in gpus:
                self._conn.execute(
                    """
                    INSERT INTO gpu_info(host, gpu_index, uuid, name, pstate,
                                         power_limit_w, vram_total_mib,
                                         sm_clock_max_mhz, throttle_mask,
                                         pcie_gen, pcie_width, updated_ts)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(host, gpu_index) DO UPDATE SET
                        uuid = excluded.uuid,
                        name = excluded.name,
                        pstate = excluded.pstate,
                        power_limit_w = excluded.power_limit_w,
                        vram_total_mib = excluded.vram_total_mib,
                        sm_clock_max_mhz = excluded.sm_clock_max_mhz,
                        throttle_mask = excluded.throttle_mask,
                        pcie_gen = excluded.pcie_gen,
                        pcie_width = excluded.pcie_width,
                        updated_ts = excluded.updated_ts
                    """,
                    (
                        host,
                        int(gpu.index),
                        gpu.uuid
                        if gpu.uuid is not None or self._gpu_uuid_nullable
                        else "",
                        gpu.name,
                        gpu.pstate,
                        gpu.power_limit_w,
                        gpu.vram_total_mib,
                        gpu.sm_clock_max_mhz,
                        gpu.throttle_mask,
                        gpu.pcie_gen,
                        gpu.pcie_width,
                        int(ts),
                    ),
                )

    def gpu_info(self) -> list[dict]:
        with self._read() as conn:
            rows = conn.execute(
                """
                SELECT host, gpu_index, uuid, name, pstate, power_limit_w,
                       vram_total_mib, sm_clock_max_mhz, throttle_mask,
                       pcie_gen, pcie_width, updated_ts
                FROM gpu_info
                ORDER BY host, gpu_index
                """
            ).fetchall()
        return [
            {
                "host": row["host"],
                "gpu_index": int(row["gpu_index"]),
                "uuid": row["uuid"],
                "name": row["name"],
                "pstate": row["pstate"],
                "power_limit_w": (
                    None
                    if row["power_limit_w"] is None
                    else float(row["power_limit_w"])
                ),
                "vram_total_mib": (
                    None
                    if row["vram_total_mib"] is None
                    else float(row["vram_total_mib"])
                ),
                "sm_clock_max_mhz": (
                    None
                    if row["sm_clock_max_mhz"] is None
                    else float(row["sm_clock_max_mhz"])
                ),
                "throttle_mask": (
                    None
                    if row["throttle_mask"] is None
                    else int(row["throttle_mask"])
                ),
                "pcie_gen": (
                    None if row["pcie_gen"] is None else int(row["pcie_gen"])
                ),
                "pcie_width": (
                    None if row["pcie_width"] is None else int(row["pcie_width"])
                ),
                "updated_ts": int(row["updated_ts"]),
            }
            for row in rows
        ]

    # ------------------------------------------------------------------
    # rollup and retention

    def rollup(self, now: int) -> None:
        """Aggregate complete raw minutes into ``rollup_1m``."""
        now = int(now)
        cutoff = now - (now % ROLLUP_PERIOD_S)

        with self._write():
            row = self._conn.execute("SELECT MAX(ts) FROM rollup_1m").fetchone()
            if row is not None and row[0] is not None:
                start = int(row[0])
            else:
                row = self._conn.execute("SELECT MIN(ts) FROM readings").fetchone()
                if row is None or row[0] is None:
                    return
                start = int(row[0]) - int(row[0]) % ROLLUP_PERIOD_S

            if start >= cutoff:
                return

            self._conn.execute(
                """
                INSERT INTO rollup_1m(sensor_id, ts, vmin, vavg, vmax)
                SELECT sensor_id, ts - ts % ?, MIN(value), AVG(value), MAX(value)
                FROM readings
                WHERE ts >= ? AND ts < ?
                GROUP BY sensor_id, ts - ts % ?
                ON CONFLICT(sensor_id, ts) DO UPDATE SET
                    vmin = excluded.vmin,
                    vavg = excluded.vavg,
                    vmax = excluded.vmax
                """,
                (ROLLUP_PERIOD_S, start, cutoff, ROLLUP_PERIOD_S),
            )

    def retention(self, now: int, days: int) -> None:
        """Delete data older than ``days``; current rows stay."""
        cutoff = int(now) - int(days) * 86400
        with self._write():
            self._conn.execute("DELETE FROM readings WHERE ts < ?", (cutoff,))
            self._conn.execute("DELETE FROM rollup_1m WHERE ts < ?", (cutoff,))
            self._conn.execute("DELETE FROM polls WHERE ts < ?", (cutoff,))
            self._conn.execute(
                "DELETE FROM events WHERE end_ts IS NOT NULL AND end_ts < ?",
                (cutoff,),
            )
            self._conn.execute(
                "DELETE FROM workload WHERE end_ts IS NOT NULL AND end_ts < ?",
                (cutoff,),
            )
            self._conn.execute("PRAGMA incremental_vacuum")

    # ------------------------------------------------------------------
    # events

    @staticmethod
    def _event(row: sqlite3.Row) -> dict:
        return {
            "id": int(row["id"]),
            "host": row["host"],
            "sensor_id": None if row["sensor_id"] is None else int(row["sensor_id"]),
            "rule": row["rule"],
            "severity": row["severity"],
            "message": row["message"],
            "start_ts": int(row["start_ts"]),
            "end_ts": None if row["end_ts"] is None else int(row["end_ts"]),
            "last_value": (
                None if row["last_value"] is None else float(row["last_value"])
            ),
            "acked_at": None if row["acked_at"] is None else int(row["acked_at"]),
        }

    def open_event(
        self,
        host: str,
        sensor_id: int | None,
        rule: str,
        severity: str,
        message: str,
        start_ts: int,
        last_value: float | None = None,
    ) -> int:
        with self._write():
            cursor = self._conn.execute(
                """
                INSERT INTO events(host, sensor_id, rule, severity, message,
                                   start_ts, last_value)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    host,
                    None if sensor_id is None else int(sensor_id),
                    rule,
                    severity,
                    message,
                    int(start_ts),
                    last_value,
                ),
            )
            return int(cursor.lastrowid)

    def update_event(self, event_id: int, value: float, ts: int) -> None:
        # ``ts`` is accepted for the caller's convenience; events carry only
        # their start, end and last value.
        with self._write():
            self._conn.execute(
                "UPDATE events SET last_value = ? WHERE id = ?",
                (value, int(event_id)),
            )

    def close_event(self, event_id: int, ts: int) -> None:
        with self._write():
            self._conn.execute(
                "UPDATE events SET end_ts = ? WHERE id = ?", (int(ts), int(event_id))
            )

    def open_events(self) -> list[dict]:
        with self._read() as conn:
            rows = conn.execute(
                f"SELECT {_EVENT_COLUMNS} FROM events WHERE end_ts IS NULL "
                "ORDER BY start_ts DESC, id DESC"
            ).fetchall()
        return [self._event(row) for row in rows]

    def events(self, frm: int, to: int, open_only: bool) -> list[dict]:
        clause = "AND end_ts IS NULL" if open_only else ""
        with self._read() as conn:
            rows = conn.execute(
                f"""
                SELECT {_EVENT_COLUMNS} FROM events
                WHERE start_ts <= ? AND (end_ts IS NULL OR end_ts >= ?) {clause}
                ORDER BY start_ts DESC, id DESC
                """,
                (int(to), int(frm)),
            ).fetchall()
        return [self._event(row) for row in rows]

    def ack(self, event_id: int, ts: int) -> None:
        with self._write():
            self._conn.execute(
                "UPDATE events SET acked_at = ? WHERE id = ?",
                (int(ts), int(event_id)),
            )

    # ------------------------------------------------------------------
    # baselines

    def baselines_get(self, sensor_id: int) -> dict[str, dict]:
        with self._read() as conn:
            rows = conn.execute(
                "SELECT bucket, n, p05, p50, p95, updated_at FROM baselines "
                "WHERE sensor_id = ? ORDER BY bucket",
                (int(sensor_id),),
            ).fetchall()
        return {
            row["bucket"]: {
                "n": int(row["n"]),
                "p05": float(row["p05"]),
                "p50": float(row["p50"]),
                "p95": float(row["p95"]),
                "updated_at": int(row["updated_at"]),
            }
            for row in rows
        }

    def baselines_put(
        self,
        sensor_id: int,
        bucket: str,
        n: int,
        p05: float,
        p50: float,
        p95: float,
        ts: int,
    ) -> None:
        with self._write():
            self._conn.execute(
                """
                INSERT OR REPLACE INTO baselines(sensor_id, bucket, n, p50, p95,
                                                 p05, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (int(sensor_id), bucket, int(n), p50, p95, p05, int(ts)),
            )
