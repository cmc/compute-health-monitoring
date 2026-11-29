"""Hourly baselines: p05/p50/p95 per sensor and load bucket.

The baseline is the 14-day picture of a sensor *at a given load*: one
percentile set for ``idle``, one for ``partial`` and one for ``full``.  A
minute covered by a warning or critical event is left out, so a failure never
becomes normal.  A bucket is only written once it has at least six hours of
raw 15 s samples (``MIN_SAMPLES`` = 1440); before that the API calls it
"learning".

Percentiles are computed from complete 1-minute averages.  The current,
still-filling minute is ignored so the hourly run at an arbitrary second does
not bias the result.
"""

from __future__ import annotations

import math
from collections import defaultdict

from .store import Store

BASELINE_WINDOW_S = 14 * 86_400
MIN_SAMPLES = 1_440
MINUTE_S = 60
EVENT_SEVERITIES = ("warning", "critical")

# One sensor's complete 1-minute averages, grouped by bucket.  Scoping the
# query to one sensor lets SQLite range-seek the (sensor_id, ts) primary key;
# a bare ``ts`` range would scan every reading in the window.
SENSOR_MINUTES_SQL = """
    SELECT r.bucket AS bucket,
           (r.ts - r.ts % ?) AS minute,
           AVG(r.value) AS minute_avg,
           COUNT(*) AS samples
    FROM readings r
    WHERE r.sensor_id = ?
      AND r.ts >= ?
      AND r.ts < ?
      AND r.bucket IS NOT NULL
    GROUP BY r.bucket, (r.ts - r.ts % ?)
"""


def _percentile(values: list[float], fraction: float) -> float:
    """Linear-interpolated percentile (the numpy default)."""
    if not values:
        raise ValueError("percentile of an empty series")
    position = (len(values) - 1) * fraction
    low = math.floor(position)
    high = math.ceil(position)
    if low == high:
        return values[low]
    weight = position - low
    return values[low] + (values[high] - values[low]) * weight


def _event_rows(conn, frm: int, now: int) -> list[tuple]:
    return conn.execute(
        """
        SELECT host, sensor_id, start_ts, end_ts FROM events
        WHERE severity IN (?, ?)
          AND start_ts < ?
          AND (end_ts IS NULL OR end_ts > ?)
        """,
        (*EVENT_SEVERITIES, int(now), int(frm)),
    ).fetchall()


def _excluded_minutes(conn, frm: int, now: int) -> tuple[dict[str, set[int]], dict[int, set[int]]]:
    """Minute starts covered by warning/critical events.

    A host-wide event (``sensor_id IS NULL``, e.g. ``host_stale`` or
    ``gpu_unreachable``) excludes every sensor of that host; a sensor event
    excludes only its own minutes.
    """
    host_minutes: dict[str, set[int]] = defaultdict(set)
    sensor_minutes: dict[int, set[int]] = defaultdict(set)

    for row in _event_rows(conn, frm, now):
        start = max(int(row["start_ts"]), int(frm))
        end = int(now) if row["end_ts"] is None else min(int(row["end_ts"]), int(now))
        if end <= start:
            continue
        target = (
            host_minutes[row["host"]]
            if row["sensor_id"] is None
            else sensor_minutes[int(row["sensor_id"])]
        )
        minute = start - start % MINUTE_S
        while minute < end:
            target.add(minute)
            minute += MINUTE_S

    return host_minutes, sensor_minutes


def recompute_baselines(store: Store, now: int) -> None:
    """Recompute every sensor × bucket baseline from the last 14 days."""
    now = int(now)
    frm = now - BASELINE_WINDOW_S
    # Only complete minutes: a reading at ``now`` itself starts a partial one.
    cutoff = now - now % MINUTE_S

    grouped: dict[tuple[int, str], list[float]] = defaultdict(list)
    counts: dict[tuple[int, str], int] = defaultdict(int)

    conn = store.reader()
    try:
        host_minutes, sensor_minutes = _excluded_minutes(conn, frm, cutoff)
        sensor_rows = conn.execute("SELECT id, host FROM sensors ORDER BY id")
        for sensor in sensor_rows:
            sensor_id = int(sensor["id"])
            host = sensor["host"]
            # Iterate the cursor: no list of Row objects for the whole window.
            cursor = conn.execute(
                SENSOR_MINUTES_SQL,
                (MINUTE_S, sensor_id, frm, cutoff, MINUTE_S),
            )
            for row in cursor:
                minute = int(row["minute"])
                if minute in host_minutes.get(host, ()):
                    continue
                if minute in sensor_minutes.get(sensor_id, ()):
                    continue
                key = (sensor_id, row["bucket"])
                grouped[key].append(float(row["minute_avg"]))
                counts[key] += int(row["samples"])
    finally:
        conn.close()

    for (sensor_id, bucket), averages in grouped.items():
        if counts[(sensor_id, bucket)] < MIN_SAMPLES:
            continue
        averages.sort()
        store.baselines_put(
            sensor_id,
            bucket,
            counts[(sensor_id, bucket)],
            _percentile(averages, 0.05),
            _percentile(averages, 0.50),
            _percentile(averages, 0.95),
            now,
        )
