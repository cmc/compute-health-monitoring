"""Tests for the dashboard API and the app entrypoint.

The app is built against a seeded temporary database with the collector
disabled (``THERMAL_DISABLE_COLLECTOR=1``), so no test opens an SSH
connection. The collector task is also skipped explicitly where a test needs
the health check to inspect stored polls instead of test mode.
"""

from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

from thermal.config import Config, HostCfg
from thermal.main import create_app, database_path, jobs_loop
from thermal.parsers import Reading
from thermal.parsers.nvidia import GpuInfo
from thermal.store import Store


def make_host(name: str) -> HostCfg:
    return HostCfg(
        name=name,
        ssh_host="192.0.2.10",
        ssh_user="thermal",
        ssh_key="/secrets/collector_ed25519",
        bmc=None,
    )


def make_config(*names: str) -> Config:
    return Config(
        poll_interval_s=15,
        retention_days=30,
        hosts=[make_host(name) for name in names],
    )


@pytest.fixture(autouse=True)
def collector_disabled(monkeypatch):
    """Every test starts in test mode unless it explicitly opts out."""
    monkeypatch.setenv("THERMAL_DISABLE_COLLECTOR", "1")


@pytest.fixture
def store(tmp_path):
    instance = Store(str(tmp_path / "thermal.db"))
    yield instance
    instance.close()


def client_for(store: Store, cfg: Config, *, collector: bool = False) -> TestClient:
    return TestClient(create_app(cfg, store, run_collector_task=collector))


def seed_gpu(store: Store, ts: int, value: float, bucket: str | None = None,
             key: str = "gpu0.core", gpu_index: int | None = 0) -> int:
    kind = "gpu_core" if key.endswith(".core") else "fan_rpm"
    reading = Reading(
        key=key,
        kind=kind,
        label=key,
        unit="°C" if kind == "gpu_core" else "RPM",
        value=value,
        gpu_index=gpu_index,
    )
    store.write_readings(
        "gpu-01", ts, [reading], None if bucket is None else {key: bucket}
    )
    row = next(row for row in store.latest() if row["key"] == key)
    return int(row["id"])


# ---------------------------------------------------------------------------
# the contract, empty database first


def test_empty_db_all_endpoints_200(store):
    cfg = make_config("gpu-01", "gpu-02")
    with client_for(store, cfg) as client:
        for path in (
            "/api/hosts",
            "/api/sensors",
            "/api/series?ids=1,2&from=0&to=100",
            "/api/summary?from=0&to=100&bins=300",
            "/api/workloads?from=0&to=100",
            "/api/unreachable",
            "/api/gpus",
            "/api/events?from=0&to=100&open=0",
            "/healthz",
        ):
            response = client.get(path)
            assert response.status_code == 200, (path, response.text)

        hosts = client.get("/api/hosts").json()
        assert [host["name"] for host in hosts] == ["gpu-01", "gpu-02"]
        for host in hosts:
            assert host["state"] == "stale"
            assert host["last_poll_ts"] is None
            assert host["last_path"] == "none"
            assert host["last_error"] is None

        assert client.get("/api/sensors").json() == []
        assert client.get("/api/series?ids=1,2&from=0&to=100").json() == {
            "from": 0,
            "to": 100,
            "series": [
                {"id": 1, "points": []},
                {"id": 2, "points": []},
            ],
        }
        summary = client.get("/api/summary?from=0&to=100&bins=300").json()
        assert summary["from"] == 0 and summary["to"] == 100
        assert summary["sensors"] == []
        assert client.get("/api/workloads?from=0&to=100").json() == []
        assert client.get("/api/unreachable").json() == []
        assert client.get("/api/events?from=0&to=100&open=0").json() == []
        assert client.get("/healthz").json() == {"ok": True}


def test_hosts_lists_configured_even_when_empty(store):
    cfg = make_config("gpu-01", "gpu-02")

    with client_for(store, cfg) as client:
        hosts = client.get("/api/hosts").json()

    # The frontend keys the whole layout off this list: it must never be
    # empty just because the database is.
    assert [host["name"] for host in hosts] == ["gpu-01", "gpu-02"]
    assert all(host["state"] == "stale" for host in hosts)
    assert all(host["last_poll_ts"] is None for host in hosts)
    assert all(host["last_path"] == "none" for host in hosts)


def test_hosts_state_path_and_fans_error(store):
    now = int(time.time())
    store.record_poll("gpu-01", now, "ssh", True, 42, None)
    store.record_poll(
        "gpu-02",
        now,
        "ssh",
        True,
        42,
        "fans_unavailable: sudo: a password is required",
    )

    with client_for(store, make_config("gpu-01", "gpu-02")) as client:
        hosts = {host["name"]: host for host in client.get("/api/hosts").json()}

    assert hosts["gpu-01"] == {
        "name": "gpu-01",
        "state": "live",
        "last_poll_ts": now,
        "last_path": "ssh",
        "last_error": None,
    }
    assert hosts["gpu-02"]["state"] == "fans_unavailable"
    assert hosts["gpu-02"]["last_poll_ts"] == now
    assert hosts["gpu-02"]["last_path"] == "ssh"
    assert hosts["gpu-02"]["last_error"] == "ipmitool needs passwordless sudo"


def test_hosts_stale_after_three_failures_reports_error(store):
    now = int(time.time())
    for offset in (30, 15, 0):
        store.record_poll(
            "gpu-02", now - offset, "none", False, 8_000, "ssh: OSError: down"
        )

    with client_for(store, make_config("gpu-02")) as client:
        host = client.get("/api/hosts").json()[0]

    assert host["state"] == "stale"
    assert host["last_poll_ts"] == now
    assert host["last_path"] == "none"
    assert host["last_error"].startswith("ssh: OSError: down")


# ---------------------------------------------------------------------------
# series, summary


def test_series_shape(store):
    base = int(time.time()) - 600
    first = seed_gpu(store, base, 60.0)
    second = seed_gpu(store, base, 30.0, key="gpu1.core", gpu_index=1)
    for offset, value in ((15, 62.0), (30, 64.0), (45, 66.0)):
        seed_gpu(store, base + offset, value)

    with client_for(store, make_config("gpu-01")) as client:
        response = client.get(
            f"/api/series?ids={first},{second},{first}"
            f"&from={base}&to={base + 100}&points=10"
        )

    assert response.status_code == 200
    body = response.json()
    assert body["from"] == base
    assert body["to"] == base + 100
    assert [series["id"] for series in body["series"]] == [first, second]

    gpu0, gpu1 = body["series"]
    assert len(gpu0["points"]) == 4
    assert len(gpu1["points"]) == 1
    for point in gpu0["points"]:
        assert len(point) == 4
        ts, vmin, vmax, vavg = point
        assert isinstance(ts, int)
        assert (ts - base) % 10 == 0
        assert vmin <= vavg <= vmax
    assert [point[1] for point in gpu0["points"]] == [60.0, 62.0, 64.0, 66.0]
    assert gpu1["points"][0][1:] == [30.0, 30.0, 30.0]


def test_summary_shape_band_length(store):
    base = int(time.time()) - 600
    sensor_id = seed_gpu(store, base, 70.0)
    for offset, value in ((20, 82.0), (40, 90.0), (60, 75.0)):
        seed_gpu(store, base + offset, value)

    with client_for(store, make_config("gpu-01")) as client:
        body = client.get(
            f"/api/summary?from={base}&to={base + 100}&bins=10"
        ).json()

    assert set(body) == {"from", "to", "sensors"}
    (row,) = body["sensors"]
    assert set(row) == {"id", "min", "avg", "max", "over_threshold_s", "band"}
    assert row["id"] == sensor_id
    assert row["min"] == 70.0 and row["max"] == 90.0
    assert len(row["band"]) == 10
    assert row["band"][0] == 70.0
    assert all(value is None or isinstance(value, float) for value in row["band"])


def test_api_gpus_shape_and_empty(store):
    cfg = make_config("gpu-01")

    with client_for(store, cfg) as client:
        assert client.get("/api/gpus").json() == []

    store.set_gpu_info(
        "gpu-01",
        1_000,
        [
            GpuInfo(
                index=4,
                uuid="GPU-4",
                name="NVIDIA RTX PRO 6000",
                pstate="P1",
                power_limit_w=250.0,
                vram_total_mib=97887.0,
                sm_clock_max_mhz=3090.0,
                throttle_mask=0x64,
                pcie_gen=5,
                pcie_width=8,
            ),
            GpuInfo(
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
            ),
            GpuInfo(index=1, uuid="GPU-1", name="NVIDIA RTX PRO 6000"),
        ],
    )

    with client_for(store, cfg) as client:
        response = client.get("/api/gpus")

    assert response.status_code == 200
    rows = response.json()
    assert [row["gpu_index"] for row in rows] == [0, 1, 4]
    by_index = {row["gpu_index"]: row for row in rows}

    assert set(by_index[4]) == {
        "host",
        "gpu_index",
        "uuid",
        "name",
        "pstate",
        "power_limit_w",
        "vram_total_mib",
        "sm_clock_max_mhz",
        "throttle_mask",
        "throttle",
        "pcie_gen",
        "pcie_width",
        "updated_ts",
    }
    assert by_index[4]["host"] == "gpu-01"
    assert by_index[4]["pstate"] == "P1"
    assert by_index[4]["throttle_mask"] == 0x64
    assert by_index[4]["throttle"] == ["PWR CAP", "SW THERMAL", "HW THERMAL"]
    assert by_index[4]["pcie_gen"] == 5
    assert by_index[4]["pcie_width"] == 8
    assert by_index[4]["updated_ts"] == 1_000

    assert by_index[0]["pstate"] == "P8"
    assert by_index[0]["throttle_mask"] == 0
    assert by_index[0]["throttle"] == []

    # A GPU whose detail columns were unavailable stays null, not zero.
    assert by_index[1]["pstate"] is None
    assert by_index[1]["throttle_mask"] is None
    assert by_index[1]["throttle"] == []
    assert by_index[1]["power_limit_w"] is None
    assert by_index[1]["vram_total_mib"] is None
    assert by_index[1]["pcie_gen"] is None


# ---------------------------------------------------------------------------
# sensors: baseline, learning, workload, open event


def test_sensors_shape_has_baseline_and_workload(store):
    ts = int(time.time()) - 120
    gpu_id = seed_gpu(store, ts, 85.0, bucket="full")
    fan_id = seed_gpu(
        store,
        ts,
        2_400.0,
        bucket="idle",
        key="ipmi.CPU_FAN",
        gpu_index=None,
    )
    store.baselines_put(gpu_id, "full", 1_920, 60.0, 70.0, 80.0, ts)
    store.set_workloads("gpu-01", ts, {0: "Llama 3.3 70B"})
    warning_id = store.open_event(
        "gpu-01", gpu_id, "gpu_hot_vs_normal", "warning", "hot", ts, 85.0
    )
    store.open_event("gpu-01", gpu_id, "gpu_hot", "info", "info", ts + 50, 86.0)

    with client_for(store, make_config("gpu-01")) as client:
        rows = client.get("/api/sensors").json()

    assert [row["id"] for row in rows] == [gpu_id, fan_id]
    by_id = {row["id"]: row for row in rows}

    gpu = by_id[gpu_id]
    assert set(gpu) == {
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
        "baseline",
        "learning",
        "present",
        "workload",
        "open_event",
    }
    assert gpu["host"] == "gpu-01"
    assert gpu["key"] == "gpu0.core"
    assert gpu["kind"] == "gpu_core"
    assert gpu["gpu_index"] == 0
    assert gpu["value"] == 85.0
    assert gpu["ts"] == ts
    assert gpu["bucket"] == "full"
    assert gpu["baseline"] == {"p05": 60.0, "p50": 70.0, "p95": 80.0}
    assert gpu["learning"] is False
    assert gpu["present"] is True
    assert gpu["workload"] == "Llama 3.3 70B"
    assert gpu["open_event"] == {
        "id": warning_id,
        "rule": "gpu_hot_vs_normal",
        "severity": "warning",
    }

    fan = by_id[fan_id]
    assert fan["gpu_index"] is None
    assert fan["baseline"] is None
    assert fan["learning"] is True
    assert fan["workload"] is None
    assert fan["open_event"] is None


# ---------------------------------------------------------------------------
# events and ack


def test_ack(store):
    event_id = store.open_event(
        "gpu-01", None, "host_stale", "critical", "SSH down", 10_000, None
    )

    with client_for(store, make_config("gpu-01")) as client:
        open_events = client.get("/api/events?from=0&to=20000&open=1").json()
        assert [event["id"] for event in open_events] == [event_id]
        assert open_events[0]["acked_at"] is None

        response = client.post(f"/api/events/{event_id}/ack")

    assert response.status_code == 200
    assert response.json() == {"ok": True}

    (event,) = store.events(0, 20_000, open_only=False)
    assert event["id"] == event_id
    assert isinstance(event["acked_at"], int)


# ---------------------------------------------------------------------------
# static SPA and the database env override


def test_static_spa_fallback(store, tmp_path, monkeypatch):
    static = tmp_path / "static"
    static.mkdir()
    (static / "index.html").write_text("<html>dashboard</html>")
    assets = static / "assets"
    assets.mkdir()
    (assets / "app.js").write_text("console.log('app')")
    monkeypatch.setenv("STATIC_DIR", str(static))

    with client_for(store, make_config("gpu-01")) as client:
        assert client.get("/").text == "<html>dashboard</html>"
        assert client.get("/hosts/gpu-01").text == "<html>dashboard</html>"
        assert client.get("/assets/app.js").text == "console.log('app')"
        assert client.get("/assets").status_code == 404
        assert client.get("/api/does-not-exist").status_code == 404
        assert client.get("/healthz").json() == {"ok": True}


def test_thermal_db_env_overrides_config(tmp_path, monkeypatch):
    cfg = Config(db_path="/data/thermal.db")

    monkeypatch.setenv("THERMAL_DB", str(tmp_path / "test.db"))
    assert database_path(cfg) == str(tmp_path / "test.db")

    monkeypatch.delenv("THERMAL_DB")
    assert database_path(cfg) == "/data/thermal.db"


# ---------------------------------------------------------------------------
# the Task 5 hook seam and the background jobs


class RecordingHooks:
    def __init__(self, cfg, store):
        self.cfg = cfg
        self.store = store
        self.polls = []
        self.baselines = []

    async def after_poll(self, host, ts):
        self.polls.append((host, ts))

    def recompute_baselines(self, now):
        self.baselines.append(now)


async def test_on_poll_closure_uses_injected_hooks(store):
    cfg = make_config("gpu-01")
    app = create_app(
        cfg, store, run_collector_task=False, hooks_factory=RecordingHooks
    )

    hooks = app.state.hooks
    assert isinstance(hooks, RecordingHooks)
    assert hooks.cfg is cfg and hooks.store is store
    assert hooks.polls == []

    await app.state.on_poll("gpu-02", 1_234)

    assert hooks.polls == [("gpu-02", 1_234)]


class StopLoop(Exception):
    pass


class FakeJobStore:
    def __init__(self):
        self.rollups = []
        self.retentions = []

    def rollup(self, now):
        self.rollups.append(now)

    def retention(self, now, days):
        self.retentions.append((now, days))


class FakeJobHooks:
    def __init__(self):
        self.baselines = []

    def recompute_baselines(self, now):
        self.baselines.append(now)


async def test_jobs_loop_rolls_every_tick_and_hourly_jobs_after_60():
    clock = [1_000]
    sleeps = 0

    async def fake_sleep(delay):
        nonlocal sleeps
        assert delay == 60
        clock[0] += delay
        sleeps += 1
        if sleeps == 61:
            raise StopLoop

    store = FakeJobStore()
    hooks = FakeJobHooks()

    with pytest.raises(StopLoop):
        await jobs_loop(
            make_config("gpu-01"),
            store,
            hooks,
            clock=lambda: clock[0],
            sleep=fake_sleep,
        )

    # Ticks 0..60: rollup on every tick; retention and baselines on the
    # first tick and again every 60th tick (3600 s).
    assert len(store.rollups) == 61
    assert store.rollups[0] == 1_000
    assert store.rollups[-1] == 1_000 + 60 * 60
    assert store.retentions == [(1_000, 30), (4_600, 30)]
    assert hooks.baselines == [1_000, 4_600]


# ---------------------------------------------------------------------------
# healthz


def test_healthz_ok_when_every_host_polled_recently(store, monkeypatch):
    monkeypatch.delenv("THERMAL_DISABLE_COLLECTOR", raising=False)
    now = int(time.time())
    store.record_poll("gpu-01", now, "ssh", True, 5, None)
    store.record_poll("gpu-02", now - 30, "ssh", True, 5, None)

    app = create_app(
        make_config("gpu-01", "gpu-02"), store, run_collector_task=False
    )
    with TestClient(app) as client:
        response = client.get("/healthz")

    assert response.status_code == 200
    assert response.json() == {"ok": True}


def test_healthz_503_when_a_host_has_no_recent_poll(store, monkeypatch):
    monkeypatch.delenv("THERMAL_DISABLE_COLLECTOR", raising=False)
    now = int(time.time())
    store.record_poll("gpu-01", now - 120, "ssh", True, 5, None)
    # gpu-02 has never polled.

    app = create_app(
        make_config("gpu-01", "gpu-02"), store, run_collector_task=False
    )
    with TestClient(app) as client:
        response = client.get("/healthz")

    assert response.status_code == 503
    assert response.json() == {"ok": False}


def test_healthz_ok_when_collector_disabled(store):
    # The autouse fixture sets THERMAL_DISABLE_COLLECTOR=1; test mode is ok
    # even with an empty database.
    app = create_app(make_config("gpu-01"), store)
    with TestClient(app) as client:
        response = client.get("/healthz")

    assert response.status_code == 200
    assert response.json() == {"ok": True}
