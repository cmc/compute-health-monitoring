"""Tests for the SQLite store: schema, writes, downsampled reads, rollup, retention."""

from __future__ import annotations

import math
import sqlite3
import threading
import time

import pytest

from thermal.parsers import Reading, Unreachable
from thermal.parsers.nvidia import GpuInfo
from thermal.store import Store


def make_store(tmp_path) -> Store:
    return Store(str(tmp_path / "thermal.db"))


def reading(
    key: str = "gpu0.core",
    kind: str = "gpu_core",
    label: str = "GPU0 core",
    unit: str = "°C",
    value: float | None = 20.0,
    gpu_index: int | None = 0,
) -> Reading:
    return Reading(
        key=key, kind=kind, label=label, unit=unit, value=value, gpu_index=gpu_index
    )


def sensor_id(store: Store, host: str, r: Reading, ts: int = 0) -> int:
    return store.upsert_sensor(host, r, ts)


# ---------------------------------------------------------------------------
# series


def test_series_preserves_peak(tmp_path):
    store = make_store(tmp_path)
    sid = sensor_id(store, "h", reading(value=20.0))

    # 10,000 raw samples fitting in 12 h, with one spike.
    frm = 1_000
    step = 4
    values = [20.0] * 10_000
    values[5_555] = 99.0
    store._conn.executemany(
        "INSERT INTO readings(sensor_id, ts, value, bucket) VALUES (?, ?, ?, NULL)",
        ((sid, frm + i * step, value) for i, value in enumerate(values)),
    )
    store._conn.commit()
    to = frm + len(values) * step

    result = store.series([sid], frm, to, points=100)

    points = result[sid]
    assert 0 < len(points) <= 100
    assert max(row[2] for row in points) == 99.0
    # Buckets are aligned to the requested start.
    assert points[0][0] == frm
    assert all(points[i][0] < points[i + 1][0] for i in range(len(points) - 1))


def test_7d_series_fast(tmp_path):
    store = make_store(tmp_path)
    ids: list[int] = []
    for index in range(60):
        ids.append(
            sensor_id(
                store,
                "h",
                reading(key=f"gpu{index}.core", label=f"GPU{index} core", value=50.0),
            )
        )

    t0 = 1_700_000_000 - (1_700_000_000 % 60)
    per_sensor = 7 * 24 * 60  # one minute for seven days
    store._conn.executemany(
        "INSERT INTO rollup_1m(sensor_id, ts, vmin, vavg, vmax) VALUES (?, ?, ?, ?, ?)",
        (
            (sid, t0 + minute * 60, 40.0 + sid % 7, 50.0 + sid % 7, 60.0 + sid % 7)
            for sid in ids
            for minute in range(per_sensor)
        ),
    )
    store._conn.commit()
    to = t0 + 7 * 86400

    started = time.perf_counter()
    result = store.series(ids, t0, to, points=2000)
    elapsed = time.perf_counter() - started

    assert elapsed < 1.0, f"series took {elapsed:.3f}s"
    assert set(result) == set(ids)
    for sid in ids:
        assert 0 < len(result[sid]) <= 2000


def test_series_uses_raw_inside_12h_and_rollup_beyond(tmp_path):
    store = make_store(tmp_path)
    sample = reading(value=10.0)
    sid = sensor_id(store, "h", sample)
    store.write_readings("h", 0, [reading(value=11.0)], buckets={sample.key: "idle"})
    store._conn.execute(
        "INSERT INTO rollup_1m(sensor_id, ts, vmin, vavg, vmax) VALUES (?, 0, 30, 31, 32)",
        (sid,),
    )
    store._conn.commit()

    raw = store.series([sid], 0, 3600, points=10)
    rolled = store.series([sid], 0, 13 * 3600, points=10)

    assert raw[sid][0][3] == 11.0
    assert rolled[sid][0][1:] == (30.0, 32.0, 31.0)


# ---------------------------------------------------------------------------
# summary


def test_summary_thresholds_and_band(tmp_path):
    store = make_store(tmp_path)
    gpu = reading(value=0.0)
    gid = sensor_id(store, "h", gpu)
    fan = reading(
        key="ipmi.CPU_FAN", kind="fan_rpm", label="CPU_FAN", unit="RPM", gpu_index=None
    )
    fid = sensor_id(store, "h", fan)
    power = reading(
        key="gpu0.power", kind="gpu_power", label="GPU0 power", unit="W", value=0.0
    )
    pid = sensor_id(store, "h", power)

    for ts, value in enumerate((70.0, 85.0, 90.0, 75.0)):
        store.write_readings("h", ts * 15, [reading(value=value)])
    for ts, value in enumerate((1000.0, 2500.0, 3000.0, 2000.0)):
        store.write_readings("h", ts * 15, [reading(
            key="ipmi.CPU_FAN", kind="fan_rpm", label="CPU_FAN", unit="RPM",
            value=value, gpu_index=None,
        )])
    for ts, value in enumerate((100.0, 500.0, 900.0, 50.0)):
        store.write_readings("h", ts * 15, [reading(
            key="gpu0.power", kind="gpu_power", label="GPU0 power", unit="W",
            value=value,
        )])

    rows = {row["id"]: row for row in store.summary(0, 60, bins=4)}

    gpu_row = rows[gid]
    assert gpu_row["min"] == 70.0
    assert gpu_row["max"] == 90.0
    assert math.isclose(gpu_row["avg"], 80.0)
    assert gpu_row["over_threshold_s"] == 30  # two samples > 80 °C, 15 s each
    assert gpu_row["band"] == [70.0, 85.0, 90.0, 75.0]

    fan_row = rows[fid]
    assert fan_row["over_threshold_s"] == 30  # two samples > 2400 RPM
    assert fan_row["band"] == [1000.0, 2500.0, 3000.0, 2000.0]

    power_row = rows[pid]
    assert power_row["over_threshold_s"] == 0
    assert power_row["min"] == 50.0
    assert power_row["max"] == 900.0


def test_summary_from_rollup_beyond_12h(tmp_path):
    store = make_store(tmp_path)
    sid = sensor_id(store, "h", reading(value=10.0))
    store._conn.executemany(
        "INSERT INTO rollup_1m(sensor_id, ts, vmin, vavg, vmax) VALUES (?, ?, ?, ?, ?)",
        [(sid, 0, 80.0, 85.0, 90.0), (sid, 60, 75.0, 80.0, 75.0),
         (sid, 120, 88.0, 90.0, 95.0)],
    )
    store._conn.commit()

    rows = store.summary(0, 43_380, bins=3)

    row = rows[0]
    assert row["id"] == sid
    assert row["min"] == 75.0
    assert row["max"] == 95.0
    assert math.isclose(row["avg"], 85.0)
    assert row["over_threshold_s"] == 120  # two minutes with vmax > 80, 60 s each
    assert row["band"] == [95.0, None, None]


def test_summary_queries_seek_not_scan(tmp_path):
    store = make_store(tmp_path)
    for table in ("readings", "rollup_1m"):
        for sql, params in (
            (Store._summary_aggregate_sql(table, "gpu_core"), (1, 0, 10)),
            (Store._summary_band_sql(table), (0, 1, 1, 0, 1, 0, 10)),
        ):
            plan = [
                row["detail"]
                for row in store._conn.execute("EXPLAIN QUERY PLAN " + sql, params)
            ]
            assert plan, (table, sql)
            assert not any(
                detail.startswith(f"SCAN {table}") for detail in plan
            ), plan


def test_1h_summary_over_3d_raw_is_fast(tmp_path):
    store = make_store(tmp_path)
    ids = [
        sensor_id(store, "h", reading(key=f"gpu{i}.core", value=50.0))
        for i in range(60)
    ]
    t0 = 1_700_000_000 - (1_700_000_000 % 15)
    per_sensor = 3 * 24 * 60 * 4  # 3 days at 15 s
    store._conn.executemany(
        "INSERT INTO readings(sensor_id, ts, value, bucket) VALUES (?, ?, ?, 'full')",
        (
            (sid, t0 + step * 15, 50.0 + (step % 20))
            for sid in ids
            for step in range(per_sensor)
        ),
    )
    store._conn.commit()
    to = t0 + 3 * 86400

    started = time.perf_counter()
    rows = store.summary(to - 3600, to, bins=60)
    elapsed = time.perf_counter() - started

    assert elapsed < 0.3, f"summary took {elapsed:.3f}s"
    assert len(rows) == 60
    assert all(len(row["band"]) == 60 for row in rows)


# ---------------------------------------------------------------------------
# retention and rollup


def test_retention_deletes_only_old(tmp_path):
    store = make_store(tmp_path)
    sid = sensor_id(store, "h", reading(value=20.0))
    now = 2_000_000_000
    cutoff = now - 30 * 86400
    old = cutoff - 3600
    fresh = cutoff + 3600

    store.write_readings("h", old, [reading(value=21.0)])
    store.write_readings("h", fresh, [reading(value=22.0)])
    store._conn.executemany(
        "INSERT INTO rollup_1m(sensor_id, ts, vmin, vavg, vmax) VALUES (?, ?, ?, ?, ?)",
        [(sid, old, 21.0, 21.0, 21.0), (sid, fresh, 22.0, 22.0, 22.0)],
    )
    store._conn.commit()
    store.record_poll("h", old, "ssh", True, 100, None)
    store.record_poll("h", fresh, "ssh", True, 100, None)

    ended_old = store.open_event("h", sid, "old_rule", "warning", "old", old)
    store.close_event(ended_old, old + 60)
    still_open = store.open_event("h", sid, "open_rule", "warning", "open", old)

    store.set_workloads("h", old, {0: "Old"})
    store.set_workloads("h", old + 60, {0: "New"})
    # Same label again: no new interval.
    store.set_workloads("h", old + 120, {0: "New"})

    store.retention(now, days=30)

    assert [row[0] for row in store._conn.execute(
        "SELECT ts FROM readings ORDER BY ts")] == [fresh]
    assert [row[0] for row in store._conn.execute(
        "SELECT ts FROM rollup_1m ORDER BY ts")] == [fresh]
    assert [row[0] for row in store._conn.execute(
        "SELECT ts FROM polls ORDER BY ts")] == [fresh]

    event_ids = [row["id"] for row in store.events(0, now, open_only=False)]
    assert event_ids == [still_open]
    assert [row["id"] for row in store.open_events()] == [still_open]

    # The ended Old interval is older than the cutoff; the open New survives.
    workload_rows = store.workloads(0, now)
    assert workload_rows == [{
        "host": "h", "gpu_index": 0, "label": "New",
        "start_ts": old + 60, "end_ts": None,
    }]


def test_rollup_and_retention_use_ts_indexes(tmp_path):
    """The every-minute rollup and hourly retention must not full-scan.

    ``rollup_1m`` and ``readings`` are ``WITHOUT ROWID`` on
    ``(sensor_id, ts)``, so a bare ``ts`` filter would otherwise scan the
    whole table while holding the writer lock.
    """
    store = make_store(tmp_path)
    queries = (
        (
            "readings_ts",
            """
            SELECT sensor_id, ts - ts % 60, MIN(value), AVG(value), MAX(value)
            FROM readings
            WHERE ts >= ? AND ts < ?
            GROUP BY sensor_id, ts - ts % 60
            """,
            (0, 60),
        ),
        ("readings_ts", "DELETE FROM readings WHERE ts < ?", (0,)),
        ("rollup_1m_ts", "DELETE FROM rollup_1m WHERE ts < ?", (0,)),
    )
    for index, sql, params in queries:
        plan = [
            row["detail"]
            for row in store._conn.execute("EXPLAIN QUERY PLAN " + sql, params)
        ]
        assert plan, (index, sql)
        assert not any(detail.startswith("SCAN ") for detail in plan), plan
        assert any(f"USING INDEX {index}" in detail for detail in plan), plan


def test_rollup_aggregates_complete_minutes(tmp_path):
    store = make_store(tmp_path)
    sid = sensor_id(store, "h", reading(value=10.0))
    for ts, value in ((0, 10.0), (15, 20.0), (30, 30.0), (45, 40.0)):
        store.write_readings("h", ts, [reading(value=value)])

    store.rollup(120)
    rows = [tuple(row) for row in store._conn.execute(
        "SELECT ts, vmin, vavg, vmax FROM rollup_1m WHERE sensor_id = ?", (sid,))]
    assert rows == [(0, 10.0, 25.0, 40.0)]

    # Running it again is idempotent.
    store.rollup(120)
    assert [tuple(row) for row in store._conn.execute(
        "SELECT COUNT(*) FROM rollup_1m")] == [(1,)]

    # A later minute is appended without repeating the first.
    for ts, value in ((60, 50.0), (75, 60.0)):
        store.write_readings("h", ts, [reading(value=value)])
    store.rollup(180)
    rows = [tuple(row) for row in store._conn.execute(
        "SELECT ts, vmin, vavg, vmax FROM rollup_1m ORDER BY ts")]
    assert rows == [(0, 10.0, 25.0, 40.0), (60, 50.0, 55.0, 60.0)]


# ---------------------------------------------------------------------------
# writes: workloads, fans, unreachable, polls


def test_workload_interval_only_on_change(tmp_path):
    store = make_store(tmp_path)
    labels = {0: "Qwen2.5 32B", 1: "Qwen2.5 32B"}
    store.set_workloads("h", 1000, labels)
    store.set_workloads("h", 1015, labels)
    store.set_workloads("h", 1030, labels)

    rows = store.workloads(0, 2000)
    assert len(rows) == 2
    assert {(row["gpu_index"], row["start_ts"], row["end_ts"]) for row in rows} == {
        (0, 1000, None),
        (1, 1000, None),
    }

    store.set_workloads("h", 1045, {0: "Llama 3.3 70B", 1: "Qwen2.5 32B"})

    rows = store.workloads(0, 2000)
    assert len(rows) == 3
    gpu0 = [row for row in rows if row["gpu_index"] == 0]
    gpu1 = [row for row in rows if row["gpu_index"] == 1]
    assert [(row["label"], row["start_ts"], row["end_ts"]) for row in gpu0] == [
        ("Qwen2.5 32B", 1000, 1045),
        ("Llama 3.3 70B", 1045, None),
    ]
    assert [(row["label"], row["start_ts"], row["end_ts"]) for row in gpu1] == [
        ("Qwen2.5 32B", 1000, None)
    ]


def test_workload_closes_unreachable_gpu(tmp_path):
    store = make_store(tmp_path)
    store.set_workloads("h", 1000, {0: "Qwen2.5 32B", 1: "Qwen2.5 32B"})

    # GPU0 fell off the bus: its interval ends at t2, GPU1 keeps running.
    store.set_workloads(
        "h", 1015, {1: "Qwen2.5 32B"}, unreachable=[0]
    )

    rows = store.workloads(0, 2000)
    gpu0 = [row for row in rows if row["gpu_index"] == 0]
    gpu1 = [row for row in rows if row["gpu_index"] == 1]
    assert [(row["start_ts"], row["end_ts"]) for row in gpu0] == [(1000, 1015)]
    assert [(row["start_ts"], row["end_ts"]) for row in gpu1] == [(1000, None)]

    # A GPU merely absent from the map (a failed poll) keeps its interval open.
    store.set_workloads("h", 1030, {1: "Qwen2.5 32B"})
    rows = store.workloads(0, 2000)
    gpu0 = [row for row in rows if row["gpu_index"] == 0]
    gpu1 = [row for row in rows if row["gpu_index"] == 1]
    assert [(row["start_ts"], row["end_ts"]) for row in gpu0] == [(1000, 1015)]
    assert [(row["start_ts"], row["end_ts"]) for row in gpu1] == [(1000, None)]


def test_fan_present_flag(tmp_path):
    store = make_store(tmp_path)
    fan = reading(
        key="ipmi.CHA_FAN1", kind="fan_rpm", label="CHA_FAN1", unit="RPM", gpu_index=None
    )
    store.write_readings("h", 1000, [reading(value=20.0)])
    store.write_readings("h", 1000, [reading(
        key=fan.key, kind=fan.kind, label=fan.label, unit=fan.unit,
        value=0.0, gpu_index=fan.gpu_index,
    )])
    store.write_readings("h", 1015, [reading(
        key=fan.key, kind=fan.kind, label=fan.label, unit=fan.unit,
        value=0.0, gpu_index=fan.gpu_index,
    )])

    row = [item for item in store.latest() if item["key"] == fan.key][0]
    assert row["present"] is False
    assert row["value"] == 0.0

    store.write_readings("h", 1030, [reading(
        key=fan.key, kind=fan.kind, label=fan.label, unit=fan.unit,
        value=500.0, gpu_index=fan.gpu_index,
    )])
    row = [item for item in store.latest() if item["key"] == fan.key][0]
    assert row["present"] is True

    # The flag is permanent: a later zero does not clear it.
    store.write_readings("h", 1045, [reading(
        key=fan.key, kind=fan.kind, label=fan.label, unit=fan.unit,
        value=0.0, gpu_index=fan.gpu_index,
    )])
    row = [item for item in store.latest() if item["key"] == fan.key][0]
    assert row["present"] is True
    assert row["value"] == 0.0

    # A non-fan sensor is present as soon as it is known.
    temp = [item for item in store.latest() if item["key"] == "gpu0.core"]
    assert temp[0]["present"] is True


def test_readings_without_value_update_last_seen(tmp_path):
    store = make_store(tmp_path)
    fan = reading(
        key="ipmi.CHA_FAN2", kind="fan_rpm", label="CHA_FAN2", unit="RPM", value=None,
        gpu_index=None,
    )
    store.write_readings("h", 500, [fan])

    row = store.latest()[0]
    sid = row["id"]
    assert row["value"] is None
    assert row["ts"] is None
    assert row["present"] is False
    assert store.sensor(sid)["last_seen"] == 500
    assert [tuple(row) for row in store._conn.execute(
        "SELECT COUNT(*) FROM readings")] == [(0,)]


def test_latest_exact_keys_and_bucket(tmp_path):
    store = make_store(tmp_path)
    sample = reading(value=42.0)
    store.write_readings("h", 1000, [sample], buckets={sample.key: "idle"})

    row = store.latest()[0]
    assert set(row) == {
        "id",
        "host",
        "key",
        "kind",
        "label",
        "unit",
        "gpu_index",
        "value",
        "ts",
        "bucket",
        "present",
    }
    assert row["value"] == 42.0
    assert row["ts"] == 1000
    assert row["bucket"] == "idle"
    assert row["present"] is True


def test_gpu_info_upsert(tmp_path):
    store = make_store(tmp_path)
    assert store.gpu_info() == []

    gpu4 = GpuInfo(
        index=4,
        uuid="GPU-4",
        name="NVIDIA RTX PRO 6000",
        pstate="P1",
        power_limit_w=250.0,
        vram_total_mib=97887.0,
        sm_clock_max_mhz=3090.0,
        throttle_mask=4,
        pcie_gen=5,
        pcie_width=16,
    )
    gpu0 = GpuInfo(
        index=0,
        uuid="GPU-0",
        name="NVIDIA RTX PRO 6000",
        pstate="P8",
        power_limit_w=250.0,
        vram_total_mib=97887.0,
        sm_clock_max_mhz=3090.0,
        throttle_mask=0,
        pcie_gen=1,
        pcie_width=16,
    )
    store.set_gpu_info("gpu-01", 1_000, [gpu4, gpu0])

    rows = {row["gpu_index"]: row for row in store.gpu_info()}
    assert set(rows) == {0, 4}
    assert rows[4] == {
        "host": "gpu-01",
        "gpu_index": 4,
        "uuid": "GPU-4",
        "name": "NVIDIA RTX PRO 6000",
        "pstate": "P1",
        "power_limit_w": 250.0,
        "vram_total_mib": 97887.0,
        "sm_clock_max_mhz": 3090.0,
        "throttle_mask": 4,
        "pcie_gen": 5,
        "pcie_width": 16,
        "updated_ts": 1_000,
    }

    # The next poll upserts one row per GPU: no duplicate, updated_ts moves.
    store.set_gpu_info(
        "gpu-01",
        1_015,
        [
            GpuInfo(
                index=4,
                uuid="GPU-4",
                name="NVIDIA RTX PRO 6000",
                pstate="P0",
                power_limit_w=250.0,
                vram_total_mib=97887.0,
                sm_clock_max_mhz=3090.0,
                throttle_mask=0x64,
                pcie_gen=5,
                pcie_width=8,
            )
        ],
    )
    rows = {row["gpu_index"]: row for row in store.gpu_info()}
    assert len(rows) == 2
    assert rows[4]["pstate"] == "P0"
    assert rows[4]["throttle_mask"] == 0x64
    assert rows[4]["pcie_width"] == 8
    assert rows[4]["updated_ts"] == 1_015
    assert rows[0]["updated_ts"] == 1_000

    # Rows are scoped by host.
    store.set_gpu_info("gpu-02", 1_015, [gpu0])
    assert {(row["host"], row["gpu_index"]) for row in store.gpu_info()} == {
        ("gpu-01", 0),
        ("gpu-01", 4),
        ("gpu-02", 0),
    }


def test_unreachable_set(tmp_path):
    store = make_store(tmp_path)
    assert store.unreachable() == []

    store.set_unreachable(
        "h", 1000, [Unreachable(2, "0000:21:00.0"), Unreachable(4, "0000:41:00.0")]
    )
    rows = store.unreachable()
    assert rows == [
        {"host": "h", "gpu_index": 2, "bus_id": "0000:21:00.0", "since_ts": 1000},
        {"host": "h", "gpu_index": 4, "bus_id": "0000:41:00.0", "since_ts": 1000},
    ]

    # A recovered GPU disappears; the still-unreachable one keeps its since_ts.
    store.set_unreachable("h", 1030, [Unreachable(2, "0000:21:00.0")])
    assert store.unreachable() == [
        {"host": "h", "gpu_index": 2, "bus_id": "0000:21:00.0", "since_ts": 1000}
    ]

    store.set_unreachable("h", 1060, [])
    assert store.unreachable() == []


def test_polls_recent_and_sensor(tmp_path):
    store = make_store(tmp_path)
    assert store.polls_recent("h", 3) == []
    assert store.sensor(999) is None

    store.record_poll("h", 1000, "ssh", True, 120, None)
    store.record_poll("h", 1015, "bmc", False, 8000, "timeout")
    store.record_poll("other", 1010, "ssh", True, 100, None)

    polls = store.polls_recent("h", 5)
    assert [poll["ts"] for poll in polls] == [1015, 1000]
    assert polls[0]["path"] == "bmc"
    assert polls[0]["ok"] is False
    assert polls[0]["duration_ms"] == 8000
    assert polls[0]["error"] == "timeout"
    assert polls[1]["ok"] is True
    assert polls[1]["error"] is None

    assert [poll["ts"] for poll in store.polls_recent("h", 1)] == [1015]

    sid = sensor_id(store, "h", reading(value=42.0), ts=1000)
    sensor = store.sensor(sid)
    assert sensor == {
        "id": sid,
        "host": "h",
        "key": "gpu0.core",
        "kind": "gpu_core",
        "label": "GPU0 core",
        "unit": "°C",
        "gpu_index": 0,
        "first_seen": 1000,
        "last_seen": 1000,
        "present": False,
    }


def test_concurrent_writes_are_serialized(tmp_path):
    store = make_store(tmp_path)
    sample = reading(value=20.0)
    sid = store.upsert_sensor("h", sample, 1000)
    event_id = store.open_event("h", sid, "gpu_abs_warn", "warning", "hot", 1000)

    errors: list[BaseException] = []
    barrier = threading.Barrier(2)

    def write_loop() -> None:
        try:
            barrier.wait()
            for i in range(300):
                store.write_readings("h", 2000 + i, [reading(value=float(i))])
        except BaseException as exc:  # noqa: BLE001 - fail the test with it
            errors.append(exc)

    def ack_loop() -> None:
        try:
            barrier.wait()
            for i in range(300):
                store.ack(event_id, 3000 + i)
        except BaseException as exc:  # noqa: BLE001 - fail the test with it
            errors.append(exc)

    threads = [threading.Thread(target=write_loop), threading.Thread(target=ack_loop)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert not errors, errors
    assert [tuple(row) for row in store._conn.execute(
        "SELECT COUNT(*) FROM readings WHERE sensor_id = ?", (sid,)
    )] == [(300,)]
    assert store.sensor(sid)["last_seen"] == 2299
    assert 3000 <= store.open_events()[0]["acked_at"] <= 3299


# ---------------------------------------------------------------------------
# events and baselines


def test_event_crud(tmp_path):
    store = make_store(tmp_path)
    sid = sensor_id(store, "h", reading(value=85.0))

    event_id = store.open_event(
        "h", sid, "gpu_abs_warn", "warning", "GPU0 is hot", 1000, last_value=85.0
    )
    assert isinstance(event_id, int)

    open_rows = store.open_events()
    assert len(open_rows) == 1
    event = open_rows[0]
    assert event == {
        "id": event_id,
        "host": "h",
        "sensor_id": sid,
        "rule": "gpu_abs_warn",
        "severity": "warning",
        "message": "GPU0 is hot",
        "start_ts": 1000,
        "end_ts": None,
        "last_value": 85.0,
        "acked_at": None,
    }

    store.update_event(event_id, 86.5, 1015)
    assert store.open_events()[0]["last_value"] == 86.5

    store.ack(event_id, 1020)
    assert store.open_events()[0]["acked_at"] == 1020

    assert len(store.events(0, 2000, open_only=True)) == 1
    store.close_event(event_id, 1100)
    assert store.open_events() == []
    assert store.events(0, 2000, open_only=True) == []
    closed = store.events(0, 2000, open_only=False)
    assert len(closed) == 1
    assert closed[0]["end_ts"] == 1100

    # Overlap filter: an event outside the window is not returned.
    assert store.events(2000, 3000, open_only=False) == []


def test_baselines_roundtrip(tmp_path):
    store = make_store(tmp_path)
    sid = sensor_id(store, "h", reading(value=50.0))
    assert store.baselines_get(sid) == {}

    store.baselines_put(sid, "full", 1440, 65.0, 72.0, 80.0, 1000)
    store.baselines_put(sid, "idle", 1600, 30.0, 35.0, 40.0, 1000)

    rows = store.baselines_get(sid)
    assert set(rows) == {"full", "idle"}
    assert rows["full"] == {
        "n": 1440, "p05": 65.0, "p50": 72.0, "p95": 80.0, "updated_at": 1000
    }
    assert rows["idle"]["p50"] == 35.0

    # Upsert replaces the row for the same bucket.
    store.baselines_put(sid, "full", 1500, 66.0, 73.0, 81.0, 2000)
    assert store.baselines_get(sid)["full"]["p50"] == 73.0


# ---------------------------------------------------------------------------
# empty database


def test_empty_db_endpoints_data(tmp_path):
    store = make_store(tmp_path)
    assert store.latest() == []
    assert store.series([], 0, 100, 50) == {}
    assert store.series([1, 2], 0, 100, 50) == {1: [], 2: []}
    assert store.summary(0, 100, 10) == []
    assert store.workloads(0, 100) == []
    assert store.unreachable() == []
    assert store.gpu_info() == []
    assert store.open_events() == []
    assert store.events(0, 100, open_only=False) == []
    assert store.polls_recent("h", 5) == []
    assert store.sensor(1) is None


def test_reader_is_read_only(tmp_path):
    store = make_store(tmp_path)
    sensor_id(store, "h", reading(value=20.0))

    conn = store.reader()
    try:
        assert conn.execute("SELECT COUNT(*) FROM sensors").fetchone()[0] == 1
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("INSERT INTO polls(host, ts) VALUES ('h', 1)")
    finally:
        conn.close()


def test_gpu_info_missing_uuid_is_null(tmp_path):
    store = make_store(tmp_path)
    store.set_gpu_info("gpu-01", 1_000, [GpuInfo(index=0, uuid=None, name="GPU0")])

    assert store.gpu_info()[0]["uuid"] is None


def test_gpu_info_missing_uuid_on_legacy_not_null_db(tmp_path):
    path = tmp_path / "thermal.db"
    conn = sqlite3.connect(path)
    conn.execute(
        """
        CREATE TABLE gpu_info (
            host TEXT NOT NULL, gpu_index INTEGER NOT NULL, uuid TEXT NOT NULL,
            name TEXT NOT NULL, pstate TEXT, power_limit_w REAL,
            vram_total_mib REAL, sm_clock_max_mhz REAL, throttle_mask INTEGER,
            pcie_gen INTEGER, pcie_width INTEGER, updated_ts INTEGER NOT NULL,
            PRIMARY KEY (host, gpu_index)
        ) WITHOUT ROWID
        """
    )
    conn.commit()
    conn.close()

    store = Store(str(path))
    store.set_gpu_info("gpu-01", 1_000, [GpuInfo(index=0, uuid=None, name="GPU0")])

    assert store.gpu_info()[0]["uuid"] == ""
