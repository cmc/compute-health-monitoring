"""Tests for the baselines job and the rules engine.

Every test builds a synthetic series in a temporary SQLite database and calls
``evaluate`` with an explicit ``now``; nothing touches the network.  The rules
engine keeps its 5-minute clear timers in a module dict, so ``reset_state``
runs before and after each test.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import time

import httpx
import pytest

from thermal.baseline import MIN_SAMPLES, SENSOR_MINUTES_SQL, recompute_baselines
from thermal.config import Config, HostCfg, NotifyCfg
from thermal.notify import Ntfy
from thermal.parsers import Reading, Unreachable
from thermal.rules import (
    EventChange,
    RulesHooks,
    evaluate,
    reset_state,
    thresholds,
)
from thermal.store import Store

BASE = 1_700_000_000 - (1_700_000_000 % 900)  # minute/15 s aligned


@pytest.fixture(autouse=True)
def fresh_rules_state():
    reset_state()
    yield
    reset_state()


@pytest.fixture
def store(tmp_path):
    instance = Store(str(tmp_path / "thermal.db"))
    yield instance
    instance.close()


def make_host(name: str) -> HostCfg:
    return HostCfg(
        name=name,
        ssh_host="192.0.2.10",
        ssh_user="thermal",
        ssh_key="/secrets/collector_ed25519",
    )


def make_config(**kwargs) -> Config:
    return Config(hosts=[make_host("gpu-01")], **kwargs)


def add(
    store: Store,
    host: str,
    ts: int,
    key: str,
    kind: str,
    value: float | None,
    *,
    bucket: str | None = None,
    label: str | None = None,
    unit: str | None = None,
    gpu_index: int | None = None,
) -> None:
    if unit is None:
        unit = {"gpu_core": "°C", "gpu_memjct": "°C", "fan_rpm": "RPM"}.get(
            kind, "%"
        )
    reading = Reading(
        key=key,
        kind=kind,
        label=label or key,
        unit=unit,
        value=value,
        gpu_index=gpu_index,
    )
    store.write_readings(
        host, int(ts), [reading], None if bucket is None else {key: bucket}
    )


def series(
    store: Store,
    host: str,
    start: int,
    end: int,
    key: str,
    kind: str,
    value,
    *,
    step: int = 15,
    bucket: str | None = None,
    label: str | None = None,
    gpu_index: int | None = None,
) -> None:
    for ts in range(int(start), int(end) + 1, step):
        add(
            store,
            host,
            ts,
            key,
            kind,
            value(ts) if callable(value) else value,
            bucket=bucket,
            label=label,
            gpu_index=gpu_index,
        )


def sensor_id(store: Store, key: str) -> int:
    return int(next(row for row in store.latest() if row["key"] == key)["id"])


def opens(changes: list[EventChange]) -> list[dict]:
    return [change.event for change in changes if change.kind == "open"]


def closes(changes: list[EventChange]) -> list[dict]:
    return [change.event for change in changes if change.kind == "close"]


# ---------------------------------------------------------------------------
# fan_dead


def test_fan_dead_only_when_present(store):
    cfg = make_config()
    # A fan that has spun before and now reads 0 twice: present -> dead.
    add(store, "gpu-01", BASE, "ipmi.CPU_FAN", "fan_rpm", 1000, label="CPU_FAN")
    add(store, "gpu-01", BASE + 15, "ipmi.CPU_FAN", "fan_rpm", 0, label="CPU_FAN")
    add(store, "gpu-01", BASE + 30, "ipmi.CPU_FAN", "fan_rpm", 0, label="CPU_FAN")
    # A fan that has never been > 0 (VRME_HS_FAN) is never present -> quiet.
    series(store, "gpu-01", BASE, BASE + 30, "ipmi.VRME_HS_FAN", "fan_rpm", 0,
           label="VRME_HS_FAN")

    changes = evaluate(store, cfg, "gpu-01", BASE + 30)

    events = opens(changes)
    assert [event["rule"] for event in events] == ["fan_dead"]
    assert events[0]["severity"] == "critical"
    assert events[0]["sensor_id"] == sensor_id(store, "ipmi.CPU_FAN")
    assert "CPU_FAN" in events[0]["message"]

    # One zero poll is not enough.
    store.close_event(events[0]["id"], BASE + 30)
    reset_state()
    series(store, "gpu-01", BASE + 45, BASE + 45, "ipmi.CPU_FAN", "fan_rpm", 900,
           label="CPU_FAN")
    series(store, "gpu-01", BASE + 60, BASE + 60, "ipmi.CPU_FAN", "fan_rpm", 0,
           label="CPU_FAN")
    assert evaluate(store, cfg, "gpu-01", BASE + 60) == []


# ---------------------------------------------------------------------------
# fan_stuck


def test_fan_stuck_ignores_pump(store):
    cfg = make_config()  # empty steady_fans -> the §14 defaults apply
    series(store, "gpu-01", BASE, BASE + 600, "gpu0.core", "gpu_core", 85.0,
           bucket="full", label="GPU0 core", gpu_index=0)
    series(store, "gpu-01", BASE, BASE + 600, "ipmi.SYS_FAN3", "fan_rpm", 620,
           label="SYS_FAN3")
    series(store, "gpu-01", BASE, BASE + 600, "ipmi.W_PUMP+", "fan_rpm", 3000,
           label="W_PUMP+")

    changes = evaluate(store, cfg, "gpu-01", BASE + 600)

    stuck = [event for event in opens(changes) if event["rule"] == "fan_stuck"]
    assert len(stuck) == 1
    assert stuck[0]["sensor_id"] == sensor_id(store, "ipmi.SYS_FAN3")
    assert stuck[0]["severity"] == "warning"
    assert "SYS_FAN3" in stuck[0]["message"]

    # The pump was exempt even though it is just as steady.
    assert all(
        event["sensor_id"] != sensor_id(store, "ipmi.W_PUMP+") for event in stuck
    )


# ---------------------------------------------------------------------------
# gpu_hot_vs_normal: 10 min to open, 5 min clear to close


def seed_hot_gpu(store: Store, start: int = BASE) -> int:
    gpu = sensor_id(store, "gpu4.core")
    store.baselines_put(gpu, "full", 1_920, 60.0, 72.0, 76.0, start)
    store.set_workloads("gpu-01", start, {4: "Qwen2.5 32B"})
    return gpu


def test_gpu_hot_vs_normal_opens_after_10min_and_closes_after_5min_clear(store):
    cfg = make_config()
    series(store, "gpu-01", BASE, BASE + 900, "gpu4.core", "gpu_core", 85.0,
           bucket="full", label="GPU4 core", gpu_index=4)
    gpu = seed_hot_gpu(store)

    # Five minutes of hot samples is not yet a 10-minute average.
    assert [
        event
        for event in opens(evaluate(store, cfg, "gpu-01", BASE + 300))
        if event["rule"] == "gpu_hot_vs_normal"
    ] == []

    opened = [
        event
        for event in opens(evaluate(store, cfg, "gpu-01", BASE + 600))
        if event["rule"] == "gpu_hot_vs_normal"
    ]
    assert [event["rule"] for event in opened] == ["gpu_hot_vs_normal"]
    assert opened[0]["severity"] == "warning"
    assert opened[0]["sensor_id"] == gpu
    assert opened[0]["message"] == (
        "GPU4 (Qwen2.5 32B) is running 85 °C at full load. "
        "Its usual full-load temperature is 72 °C (14-day median)."
    )

    # Still holding: only last_value moves, no second open.
    assert evaluate(store, cfg, "gpu-01", BASE + 615) == []
    assert len(
        [event for event in store.open_events() if event["rule"] == "gpu_hot_vs_normal"]
    ) == 1

    # The GPU cools at BASE+900. The condition is clear from then on; the
    # event closes 5 minutes later, not before.
    series(store, "gpu-01", BASE + 900, BASE + 1200, "gpu4.core", "gpu_core", 72.0,
           bucket="full", label="GPU4 core", gpu_index=4)
    assert evaluate(store, cfg, "gpu-01", BASE + 900) == []
    assert evaluate(store, cfg, "gpu-01", BASE + 1199) == []
    closed = [
        event
        for event in closes(evaluate(store, cfg, "gpu-01", BASE + 1200))
        if event["rule"] == "gpu_hot_vs_normal"
    ]
    assert [event["rule"] for event in closed] == ["gpu_hot_vs_normal"]
    assert closed[0]["id"] == opened[0]["id"]
    assert closed[0]["end_ts"] == BASE + 1200
    assert store.open_events() == []


def test_no_duplicate_open_event(store):
    cfg = make_config()
    series(store, "gpu-01", BASE, BASE + 600, "gpu4.core", "gpu_core", 85.0,
           bucket="full", label="GPU4 core", gpu_index=4)
    seed_hot_gpu(store)

    first = [
        event
        for event in opens(evaluate(store, cfg, "gpu-01", BASE + 600))
        if event["rule"] == "gpu_hot_vs_normal"
    ]
    second = [
        event
        for event in opens(evaluate(store, cfg, "gpu-01", BASE + 600))
        if event["rule"] == "gpu_hot_vs_normal"
    ]
    third = [
        event
        for event in opens(evaluate(store, cfg, "gpu-01", BASE + 615))
        if event["rule"] == "gpu_hot_vs_normal"
    ]

    assert len(first) == 1
    assert second == [] and third == []
    assert (
        len(
            [
                event
                for event in store.open_events()
                if event["rule"] == "gpu_hot_vs_normal"
            ]
        )
        == 1
    )


def test_learning_bucket_no_deviation_event(store):
    cfg = make_config()
    # Same hot GPU, but no baseline has been computed for "full".
    series(store, "gpu-01", BASE, BASE + 600, "gpu4.core", "gpu_core", 85.0,
           bucket="full", label="GPU4 core", gpu_index=4)

    changes = evaluate(store, cfg, "gpu-01", BASE + 600)
    assert [event for event in opens(changes) if event["rule"].endswith("_vs_normal")] == []
    assert [event for event in store.open_events() if event["rule"].endswith("_vs_normal")] == []


# ---------------------------------------------------------------------------
# gpu_unreachable


def test_gpu_unreachable_opens_immediately(store):
    cfg = make_config()
    store.record_poll("gpu-02", BASE, "ssh", True, 42, None)
    store.set_unreachable("gpu-02", BASE, [Unreachable(2, "0000:21:00.0")])

    changes = evaluate(store, cfg, "gpu-02", BASE)

    opened = opens(changes)
    assert [event["rule"] for event in opened] == ["gpu_unreachable"]
    assert opened[0]["severity"] == "warning"
    assert opened[0]["sensor_id"] is None
    assert opened[0]["message"] == (
        "GPU 02 GPU2 (0000:21:00.0) is not reachable by the NVIDIA driver."
    )

    # The card returns. Close after a 5-minute clear, not at once.
    store.set_unreachable("gpu-02", BASE + 15, [])
    store.record_poll("gpu-02", BASE + 15, "ssh", True, 42, None)
    assert evaluate(store, cfg, "gpu-02", BASE + 15) == []
    assert evaluate(store, cfg, "gpu-02", BASE + 314) == []
    closed = closes(evaluate(store, cfg, "gpu-02", BASE + 315))
    assert [event["rule"] for event in closed] == ["gpu_unreachable"]


# ---------------------------------------------------------------------------
# baselines


def test_baseline_excludes_event_minutes(store):
    now = BASE + 10 * 3600 + 15
    key = "gpu0.core"
    # This sensor row does not exist yet; create it with the first sample.
    series(store, "gpu-01", BASE, BASE + 10 * 3600, key, "gpu_core", 70.0,
           bucket="full", label="GPU0 core", gpu_index=0)
    gpu = sensor_id(store, key)

    # A two-hour warning event, fully inside the series; its samples are hot.
    event_start, event_end = BASE + 3600, BASE + 3600 + 7200
    series(
        store,
        "gpu-01",
        event_start,
        event_end - 15,
        key,
        "gpu_core",
        120.0,
        bucket="full",
        label="GPU0 core",
        gpu_index=0,
    )
    event = store.open_event(
        "gpu-01", gpu, "gpu_abs_hot", "warning", "hot", event_start, 120.0
    )
    store.close_event(event, event_end)

    recompute_baselines(store, now)

    baseline = store.baselines_get(gpu)["full"]
    # 10 h of 15 s samples = 2400; 2 h inside the event = 480 excluded.
    assert baseline["n"] == 2400 - 480
    assert baseline["n"] >= MIN_SAMPLES
    assert baseline["p50"] == 70.0
    assert baseline["p95"] == 70.0
    assert baseline["p05"] == 70.0
    assert baseline["updated_at"] == now


def test_baseline_needs_six_hours(store):
    series(store, "gpu-01", BASE, BASE + 5 * 3600, "gpu0.core", "gpu_core", 70.0,
           bucket="full", label="GPU0 core", gpu_index=0)
    gpu = sensor_id(store, "gpu0.core")

    recompute_baselines(store, BASE + 5 * 3600 + 15)

    assert store.baselines_get(gpu) == {}


# ---------------------------------------------------------------------------
# fan_dead when IPMI itself is unavailable
# ---------------------------------------------------------------------------


def seed_present_fan(store: Store) -> None:
    """A fan that has spun before, so ``sensors.present`` is set."""
    add(store, "gpu-01", BASE, "ipmi.CHA_FAN1", "fan_rpm", 900, label="CHA_FAN1")


def add_poll_sensor(store: Store, ts: int) -> None:
    """A GPU reading that keeps the poll non-empty while the fans are missing."""
    add(
        store,
        "gpu-01",
        ts,
        "gpu0.core",
        "gpu_core",
        40.0,
        bucket="idle",
        label="GPU0 core",
        gpu_index=0,
    )


def test_fan_dead_silent_when_fans_unavailable(store):
    cfg = make_config()
    seed_present_fan(store)
    # SSH succeeded but the IPMI fan section failed: the poll carries the
    # collector's marker and no fan samples.
    for ts in (BASE + 15, BASE + 30):
        add_poll_sensor(store, ts)
        store.record_poll(
            "gpu-01",
            ts,
            "ssh",
            True,
            20,
            "fans_unavailable: sudo: a password is required",
        )

    changes = evaluate(store, cfg, "gpu-01", BASE + 30)

    assert [event for event in opens(changes) if event["rule"] == "fan_dead"] == []
    assert [event for event in store.open_events() if event["rule"] == "fan_dead"] == []


def test_fan_dead_silent_when_no_fan_reported(store):
    cfg = make_config()
    seed_present_fan(store)
    # Successful polls without an error marker, but no fan on the host
    # reported at all (the driver answered, IPMI was empty).
    for ts in (BASE + 15, BASE + 30):
        add_poll_sensor(store, ts)
        store.record_poll("gpu-01", ts, "ssh", True, 20, None)

    changes = evaluate(store, cfg, "gpu-01", BASE + 30)

    assert [event for event in opens(changes) if event["rule"] == "fan_dead"] == []


def test_fan_dead_closes_when_fans_unavailable(store):
    cfg = make_config()
    seed_present_fan(store)
    for ts in (BASE + 15, BASE + 30):
        add(store, "gpu-01", ts, "ipmi.CHA_FAN1", "fan_rpm", 0, label="CHA_FAN1")
        store.record_poll("gpu-01", ts, "ssh", True, 20, None)
    opened = [
        event
        for event in opens(evaluate(store, cfg, "gpu-01", BASE + 30))
        if event["rule"] == "fan_dead"
    ]
    assert [event["rule"] for event in opened] == ["fan_dead"]

    # IPMI stops answering: the rule cannot tell whether the fan is dead, so
    # the event clears after 5 minutes instead of staying open forever.
    for ts in (BASE + 45, BASE + 60):
        add_poll_sensor(store, ts)
        store.record_poll(
            "gpu-01", ts, "ssh", True, 20, "fans_unavailable: 0 fan rows"
        )
    assert evaluate(store, cfg, "gpu-01", BASE + 60) == []
    closed = closes(evaluate(store, cfg, "gpu-01", BASE + 360))

    assert [event["rule"] for event in closed] == ["fan_dead"]
    assert store.open_events() == []


def test_fan_dead_zero_still_fires_with_ipmi_ok(store):
    cfg = make_config()
    seed_present_fan(store)
    for ts in (BASE + 15, BASE + 30):
        add(store, "gpu-01", ts, "ipmi.CHA_FAN1", "fan_rpm", 0, label="CHA_FAN1")
        store.record_poll("gpu-01", ts, "ssh", True, 20, None)

    changes = evaluate(store, cfg, "gpu-01", BASE + 30)

    dead = [event for event in opens(changes) if event["rule"] == "fan_dead"]
    assert [event["rule"] for event in dead] == ["fan_dead"]
    assert dead[0]["sensor_id"] == sensor_id(store, "ipmi.CHA_FAN1")


# ---------------------------------------------------------------------------
# an event closes when its rule can no longer evaluate
# ---------------------------------------------------------------------------


def test_fan_low_closes_when_bucket_goes_learning(store):
    cfg = make_config()
    series(store, "gpu-01", BASE, BASE + 600, "ipmi.CHA_FAN1", "fan_rpm", 500,
           bucket="full", label="CHA_FAN1")
    fan = sensor_id(store, "ipmi.CHA_FAN1")
    store.baselines_put(fan, "full", 1_920, 800, 1_000, 1_200, BASE)

    opened = [
        event
        for event in opens(evaluate(store, cfg, "gpu-01", BASE + 600))
        if event["rule"] == "fan_low_vs_normal"
    ]
    assert [event["rule"] for event in opened] == ["fan_low_vs_normal"]

    # The host moves to "partial", a bucket with no baseline yet.  The rule
    # cannot evaluate, so it must start its 5-minute clear timer instead of
    # being skipped (which would leave the event open forever).
    series(store, "gpu-01", BASE + 615, BASE + 915, "ipmi.CHA_FAN1", "fan_rpm",
           500, bucket="partial", label="CHA_FAN1")
    assert evaluate(store, cfg, "gpu-01", BASE + 615) == []
    assert evaluate(store, cfg, "gpu-01", BASE + 914) == []
    closed = closes(evaluate(store, cfg, "gpu-01", BASE + 915))

    assert [event["rule"] for event in closed] == ["fan_low_vs_normal"]
    assert closed[0]["id"] == opened[0]["id"]
    assert store.open_events() == []


# ---------------------------------------------------------------------------
# a workload transition does not compare against the old bucket's data
# ---------------------------------------------------------------------------


def test_full_to_idle_transition_opens_no_deviation(store):
    cfg = make_config()
    series(store, "gpu-01", BASE, BASE + 600, "gpu0.core", "gpu_core", 85.0,
           bucket="full", label="GPU0 core", gpu_index=0)
    gpu = sensor_id(store, "gpu0.core")
    store.baselines_put(gpu, "full", 1_920, 60.0, 72.0, 76.0, BASE)
    store.baselines_put(gpu, "idle", 1_920, 25.0, 35.0, 42.0, BASE)

    # The host goes idle but is still cooling: the first idle samples are hot
    # (80, 75, 70, 65 °C) before settling at 35 °C.  At the transition the
    # window is almost all full-load samples, and the few idle ones exceed the
    # idle baseline.  Comparing either the mixed window or a one-sample "idle
    # average" against the idle baseline would open a false deviation event.
    hot_idle = {BASE + 615: 80.0, BASE + 630: 75.0, BASE + 645: 70.0, BASE + 660: 65.0}
    series(
        store,
        "gpu-01",
        BASE + 615,
        BASE + 1200,
        "gpu0.core",
        "gpu_core",
        lambda ts: hot_idle.get(ts, 35.0),
        bucket="idle",
        label="GPU0 core",
        gpu_index=0,
    )

    for now in (
        BASE + 615,
        BASE + 705,
        BASE + 795,
        BASE + 885,
        BASE + 975,
        BASE + 1_065,
        BASE + 1_200,
    ):
        changes = evaluate(store, cfg, "gpu-01", now)
        assert [
            event for event in opens(changes) if event["rule"].endswith("_vs_normal")
        ] == []

    assert [
        event for event in store.open_events() if event["rule"].endswith("_vs_normal")
    ] == []


# ---------------------------------------------------------------------------
# absolute temperature rules escalate instead of both opening
# ---------------------------------------------------------------------------


def test_abs_hot_is_the_only_open_at_91c(store):
    cfg = make_config()
    add(store, "gpu-01", BASE, "gpu0.core", "gpu_core", 91.0, bucket="full",
        label="GPU0 core", gpu_index=0)

    changes = evaluate(store, cfg, "gpu-01", BASE)

    assert [event["rule"] for event in opens(changes)] == ["gpu_abs_hot"]

    # The same escalation applies to memory junction temperatures.
    add(store, "gpu-01", BASE + 15, "gpu0.memjct", "gpu_memjct", 110.0,
        bucket="full", label="GPU0 memory junction", gpu_index=0)
    changes = evaluate(store, cfg, "gpu-01", BASE + 15)

    assert [event["rule"] for event in opens(changes)] == ["memjct_abs_hot"]
    assert sorted(event["rule"] for event in store.open_events()) == [
        "gpu_abs_hot",
        "memjct_abs_hot",
    ]


def test_abs_hot_escalates_from_abs_warn(store):
    cfg = make_config()
    add(store, "gpu-01", BASE, "gpu0.core", "gpu_core", 85.0, bucket="full",
        label="GPU0 core", gpu_index=0)
    opened = opens(evaluate(store, cfg, "gpu-01", BASE))
    assert [event["rule"] for event in opened] == ["gpu_abs_warn"]

    add(store, "gpu-01", BASE + 15, "gpu0.core", "gpu_core", 91.0, bucket="full",
        label="GPU0 core", gpu_index=0)
    changes = evaluate(store, cfg, "gpu-01", BASE + 15)

    assert [event["rule"] for event in opens(changes)] == ["gpu_abs_hot"]
    assert [event["rule"] for event in closes(changes)] == ["gpu_abs_warn"]
    assert [event["rule"] for event in store.open_events()] == ["gpu_abs_hot"]


# ---------------------------------------------------------------------------
# host_stale
# ---------------------------------------------------------------------------


def test_host_stale_opens_and_closes(store):
    cfg = make_config()
    for ts in (BASE, BASE + 15, BASE + 30):
        store.record_poll("gpu-01", ts, "none", False, 10, "ConnectTimeout")

    opened = opens(evaluate(store, cfg, "gpu-01", BASE + 30))
    assert [event["rule"] for event in opened] == ["host_stale"]
    assert "has not answered for 3 polls" in opened[0]["message"]

    # The host answers again: a 5-minute clear, then the close.
    store.record_poll("gpu-01", BASE + 45, "ssh", True, 10, None)
    assert evaluate(store, cfg, "gpu-01", BASE + 45) == []
    assert evaluate(store, cfg, "gpu-01", BASE + 344) == []
    closed = closes(evaluate(store, cfg, "gpu-01", BASE + 345))

    assert [event["rule"] for event in closed] == ["host_stale"]
    assert store.open_events() == []


# ---------------------------------------------------------------------------
# config: steady_fans extends the defaults, unknown keys warn
# ---------------------------------------------------------------------------


def test_steady_fans_config_extends_defaults(store):
    cfg = make_config(steady_fans=[r"SYS_FAN3"])
    series(store, "gpu-01", BASE, BASE + 600, "gpu0.core", "gpu_core", 85.0,
           bucket="full", label="GPU0 core", gpu_index=0)
    series(store, "gpu-01", BASE, BASE + 600, "ipmi.SYS_FAN3", "fan_rpm", 620,
           label="SYS_FAN3")
    series(store, "gpu-01", BASE, BASE + 600, "ipmi.W_PUMP+", "fan_rpm", 3_000,
           label="W_PUMP+")

    changes = evaluate(store, cfg, "gpu-01", BASE + 600)

    # The configured fan and the §14 pump default are both exempt.
    assert [event for event in opens(changes) if event["rule"] == "fan_stuck"] == []


def test_unknown_threshold_key_warns(store, caplog):
    cfg = make_config(thresholds={"window_s": 60, "fan_dead_pollz": 4})

    with caplog.at_level(logging.WARNING, logger="thermal.rules"):
        values = thresholds(cfg)

    assert values["window_s"] == 60
    assert "fan_dead_pollz" in caplog.text
    assert "window_s" not in caplog.text


# ---------------------------------------------------------------------------
# delivery is off the poll loop
# ---------------------------------------------------------------------------


async def test_after_poll_does_not_wait_for_a_slow_push(store):
    cfg = make_config(
        notify=NotifyCfg(
            dashboard_url="https://dash.example/",
            ntfy_enabled=True,
            ntfy_url="https://ntfy.example",
            ntfy_topic="thermal",
            ntfy_token="secret-token",
        )
    )
    add(store, "gpu-01", BASE, "gpu0.core", "gpu_core", 95.0, bucket="full",
        label="GPU0 core", gpu_index=0)

    async def slow(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(30)
        return httpx.Response(200)

    hooks = RulesHooks(cfg, store)
    hooks.ntfy = Ntfy(cfg.notify, transport=httpx.MockTransport(slow))
    try:
        started = time.monotonic()
        await hooks.after_poll("gpu-01", BASE)
        elapsed = time.monotonic() - started
    finally:
        await hooks.aclose()

    assert elapsed < 1.0


# ---------------------------------------------------------------------------
# baseline query cost
# ---------------------------------------------------------------------------


class RecordingConnection:
    """Delegates to a real reader and remembers the statements executed."""

    def __init__(self, conn, statements: list[str]):
        self._conn = conn
        self.statements = statements

    def execute(self, statement, parameters=()):
        self.statements.append(" ".join(str(statement).split()))
        return self._conn.execute(statement, parameters)

    def close(self) -> None:
        self._conn.close()


def test_baseline_query_seeks_the_primary_key(store, monkeypatch):
    series(store, "gpu-01", BASE, BASE + 120, "gpu0.core", "gpu_core", 70.0,
           bucket="full", label="GPU0 core", gpu_index=0)
    statements: list[str] = []
    real_reader = store.reader

    def reader():
        return RecordingConnection(real_reader(), statements)

    monkeypatch.setattr(store, "reader", reader)
    recompute_baselines(store, BASE + 150)

    query = next(row for row in statements if "FROM readings" in row)
    # The job scopes each readings query to one sensor, so SQLite can seek the
    # (sensor_id, ts) primary key instead of scanning every reading in the
    # 14-day window.
    assert query == " ".join(SENSOR_MINUTES_SQL.split())
    assert "r.sensor_id = ?" in query

    conn = real_reader()
    try:
        plan = " ".join(
            str(row["detail"])
            for row in conn.execute(
                "EXPLAIN QUERY PLAN " + SENSOR_MINUTES_SQL,
                (60, 1, BASE, BASE + 600, 60),
            )
        )
    finally:
        conn.close()

    assert "SEARCH" in plan
    assert "PRIMARY KEY" in plan
    assert "SCAN" not in plan


def test_baseline_sixty_sensors_two_days_under_five_seconds(tmp_path):
    path = str(tmp_path / "perf.db")
    instance = Store(path)
    now = BASE + 2 * 86_400
    frm = now - 2 * 86_400
    try:
        conn = sqlite3.connect(path)
        try:
            conn.executemany(
                "INSERT INTO sensors(id, host, key, kind, label, unit, gpu_index, "
                "first_seen, last_seen, present) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        sensor,
                        "gpu-01",
                        f"gpu{sensor}.core",
                        "gpu_core",
                        f"GPU{sensor} core",
                        "°C",
                        sensor,
                        frm,
                        now,
                        1,
                    )
                    for sensor in range(1, 61)
                ],
            )
            conn.executemany(
                "INSERT INTO readings(sensor_id, ts, value, bucket) "
                "VALUES (?, ?, ?, ?)",
                (
                    (sensor, ts, 60.0 + sensor % 7, "full")
                    for sensor in range(1, 61)
                    for ts in range(frm, now, 15)
                ),
            )
            conn.commit()
        finally:
            conn.close()

        started = time.monotonic()
        recompute_baselines(instance, now)
        elapsed = time.monotonic() - started

        assert elapsed < 5.0
        assert instance.baselines_get(1)["full"]["n"] == (2 * 86_400) // 15
    finally:
        instance.close()


# ---------------------------------------------------------------------------
# the app's default hook
# ---------------------------------------------------------------------------


def test_default_hooks_factory_is_rules_hooks(tmp_path):
    from thermal.main import create_app

    instance = Store(str(tmp_path / "app.db"))
    try:
        app = create_app(make_config(), instance, run_collector_task=False)
        assert isinstance(app.state.hooks, RulesHooks)
        assert app.state.hooks.cfg.retention_days == 30
    finally:
        instance.close()
