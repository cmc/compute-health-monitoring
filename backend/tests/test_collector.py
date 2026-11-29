"""Tests for the SSH/BMC sources and the polling collector.

The collector tests feed the captured fixtures through a FakeSource joined by
the same ``@@`` markers the real SSH command emits, so no test touches the
network. The SSH source itself is tested against a fake ``asyncssh.connect``.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

from thermal.collector import (
    host_state,
    poll_host,
    run_collector,
    split_sections,
)
from thermal.config import BmcCfg, Config, HostCfg, load_config
from thermal.parsers import parse_ipmi, parse_nvidia_gpus
from thermal.sources import BmcSource, SshSource
from thermal.store import Store

FIXTURES = Path(__file__).resolve().parent / "fixtures"
REPO_ROOT = Path(__file__).resolve().parents[2]
HOSTS_YAML = REPO_ROOT / "config" / "hosts.yaml"


def fixture_text(name: str) -> str:
    return (FIXTURES / name).read_text()


def fake_output(name: str) -> str:
    """The v2 fixture texts joined by the markers the SSH command prints."""
    return (
        fixture_text(f"{name}.nvidia_gpu_v2.txt")
        + "\n@@APPS\n"
        + fixture_text(f"{name}.nvidia_apps.txt")
        + "\n@@PS\n"
        + fixture_text(f"{name}.ps.txt")
        + "\n@@IPMI\n"
        + fixture_text(f"{name}.ipmi_sensor.txt")
    )


@pytest.fixture(scope="module")
def rules():
    return load_config(str(HOSTS_YAML)).workload_labels


def make_host(name: str = "gpu-01", bmc: BmcCfg | None = None) -> HostCfg:
    return HostCfg(
        name=name,
        ssh_host="192.0.2.10",
        ssh_user="thermal",
        ssh_key="/secrets/collector_ed25519",
        bmc=bmc,
    )


def make_config(*hosts: HostCfg, rules=None) -> Config:
    return Config(hosts=list(hosts), workload_labels=rules or [])


def make_store(tmp_path) -> Store:
    return Store(str(tmp_path / "thermal.db"))


class FakeSource:
    """A source fed one canned response per call; a response may raise."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls: list[str] = []

    async def run(self, cmd: str = "", timeout: float = 8):
        self.calls.append(cmd)
        if not self.responses:
            raise AssertionError("FakeSource ran out of responses")
        item = self.responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        if isinstance(item, tuple):
            return item
        return (0, item, "")


def latest_by_key(store: Store) -> dict[str, dict]:
    return {row["key"]: row for row in store.latest()}


# ---------------------------------------------------------------------------
# SSH path


async def test_poll_writes_readings_and_workloads(tmp_path, rules):
    store = make_store(tmp_path)
    host = make_host()
    src = FakeSource([fake_output("gpu-01")])

    result = await poll_host(host, src, store, make_config(host, rules=rules), 1_000)

    assert result.ok is True
    assert result.path == "ssh"
    assert result.ts == 1_000
    assert len(src.calls) == 1
    assert "nvidia-smi --query-gpu=" in src.calls[0]
    assert "@@IPMI" in src.calls[0]

    rows = latest_by_key(store)
    keys = set(rows)

    # 6 GPUs x (core, tlimit, fan, power, util, mem_util, vram_used, sm_clock);
    # mem-junction is N/A everywhere.
    gpu_keys = {key for key in keys if key.startswith("gpu")}
    assert len(gpu_keys) == 48
    assert rows["gpu0.core"]["value"] == 64.0
    assert rows["gpu0.core"]["kind"] == "gpu_core"
    assert rows["gpu5.util"]["value"] == 100.0
    assert rows["gpu4.tlimit"]["value"] == 17.0
    assert rows["gpu4.vram_used"]["value"] == 91366.0
    assert rows["gpu4.sm_clock"]["value"] == 2287.0
    assert rows["gpu4.mem_util"]["value"] == 50.0
    assert "gpu0.memjct" not in keys

    gpus = {row["gpu_index"]: row for row in store.gpu_info()}
    assert len(gpus) == 6
    assert gpus[4]["pstate"] == "P1"
    assert gpus[4]["throttle_mask"] == 4
    assert gpus[4]["pcie_gen"] == 5 and gpus[4]["pcie_width"] == 16
    assert gpus[5]["pcie_width"] == 8

    # 14 fan rows (some 'na', still kept) and 20 temperature rows.
    fans = [row for row in rows.values() if row["kind"] == "fan_rpm"]
    temps = [row for row in rows.values() if row["kind"] in ("cpu_temp", "board_temp")]
    assert len(fans) == 14
    assert len(temps) == 20
    assert rows["ipmi.CPU_FAN"]["value"] == 2400.0
    assert rows["ipmi.W_PUMP+"]["value"] == 3240.0
    assert rows["ipmi.CHA_FAN1"]["value"] is None
    assert rows["ipmi.CPU Package Temp"]["value"] == 71.0
    assert len(rows) == 48 + 34

    # GPUs 0-3 idle, 4-5 fully loaded; everything else follows the host max.
    assert rows["gpu0.core"]["bucket"] == "idle"
    assert rows["gpu4.core"]["bucket"] == "full"
    assert rows["ipmi.CPU_FAN"]["bucket"] == "full"

    assert store.unreachable() == []
    labels = {row["gpu_index"]: row["label"] for row in store.workloads(1_000, 1_015)}
    assert labels == {
        0: "Llama 3.3 70B",
        1: "Llama 3.3 70B",
        2: "Llama 3.3 70B",
        3: "Llama 3.3 70B",
        4: "Qwen2.5 32B",
        5: "Qwen2.5 32B",
    }

    polls = store.polls_recent(host.name, 5)
    assert [poll["path"] for poll in polls] == ["ssh"]
    assert polls[0]["ok"] is True
    assert polls[0]["error"] is None
    assert host_state(store, host.name) == "live"


async def testlambda__fans_unavailable_state(tmp_path, rules):
    store = make_store(tmp_path)
    host = make_host("gpu-02")
    src = FakeSource([fake_output("gpu-02")])

    result = await poll_host(host, src, store, make_config(host, rules=rules), 2_000)

    # SSH works, only the sudo ipmitool part fails -> not a failed poll.
    assert result.ok is True
    assert result.path == "ssh"
    assert result.fans == 0
    assert host_state(store, host.name) == "fans_unavailable"

    rows = latest_by_key(store)
    assert len([key for key in rows if key.startswith("gpu")]) == 40
    assert not any(row["kind"] == "fan_rpm" for row in rows.values())
    assert rows["gpu3.core"]["value"] == 26.0
    assert rows["gpu4.vram_used"]["value"] == 91260.0

    assert store.unreachable() == []
    labels = {row["gpu_index"]: row["label"] for row in store.workloads(2_000, 2_015)}
    assert labels == {
        0: "Qwen2.5 32B",
        1: "Qwen2.5 32B",
        2: "Qwen2.5 32B",
        3: "Qwen2.5 32B",
        4: "Idle",
    }

    poll = store.polls_recent(host.name, 1)[0]
    assert poll["ok"] is True
    assert poll["error"].startswith("fans_unavailable")
    assert "sudo:" in poll["error"]

    # Keeping the sentinel out of the state machine's way on the next live poll.
    await poll_host(
        host,
        FakeSource([fake_output("gpu-02")]),
        store,
        make_config(host, rules=rules),
        2_015,
    )
    assert host_state(store, host.name) == "fans_unavailable"


async def test_partial_nvidia_output_keeps_other_gpus(tmp_path, rules):
    """A card that fell off the bus must not drop the rest of the CSV."""
    store = make_store(tmp_path)
    host = make_host("gpu-02")
    lines = [
        line
        for line in fixture_text("gpu-02.nvidia_gpu_v2.txt").splitlines()
        if not line.startswith("2, ")
    ]
    gpu_text = "\n".join(
        ["Unable to determine the device handle for GPU2: 0000:21:00.0: Unknown Error"]
        + lines
    )
    output = (
        gpu_text
        + "\n@@APPS\n"
        + fixture_text("gpu-02.nvidia_apps.txt")
        + "\n@@PS\n"
        + fixture_text("gpu-02.ps.txt")
        + "\n@@IPMI\n"
        + fixture_text("gpu-02.ipmi_sensor.txt")
    )

    result = await poll_host(
        host, FakeSource([output]), store, make_config(host, rules=rules), 3_000
    )

    assert result.ok is True
    assert {row["gpu_index"] for row in store.gpu_info()} == {0, 1, 3, 4}
    assert [
        {"gpu_index": item["gpu_index"], "bus_id": item["bus_id"]}
        for item in store.unreachable()
    ] == [{"gpu_index": 2, "bus_id": "0000:21:00.0"}]
    rows = latest_by_key(store)
    assert rows["gpu0.core"]["value"] == 27.0
    assert rows["gpu3.core"]["value"] == 26.0
    assert "gpu2.core" not in rows


async def test_buckets_follow_own_gpu_and_host_max(tmp_path):
    store = make_store(tmp_path)
    host = make_host()
    gpu_csv = "\n".join(
        f"{index}, GPU-{index}, Fake GPU, P8, 50, 60, N/A, 40, 100, 250, {util},"
        f" 0, 1, 1000, 300, 3000, 0x0, 1, 16"
        for index, util in ((0, 5), (1, 10), (2, 70), (3, 80))
    )
    output = (
        gpu_csv
        + "\n@@APPS\n\n@@PS\n\n@@IPMI\nCPU_FAN | 3000 | RPM | ok\n"
    )

    await poll_host(host, FakeSource([output]), store, make_config(host), 1_000)

    rows = latest_by_key(store)
    # A GPU's own utilisation picks its bucket...
    assert rows["gpu0.core"]["bucket"] == "idle"
    assert rows["gpu1.core"]["bucket"] == "partial"  # exactly 10 %
    assert rows["gpu2.core"]["bucket"] == "partial"  # exactly 70 %
    assert rows["gpu3.core"]["bucket"] == "full"
    # ...everything else uses the host maximum (80 %).
    assert rows["ipmi.CPU_FAN"]["bucket"] == "full"
    assert rows["ipmi.CPU_FAN"]["kind"] == "fan_rpm"


def test_split_sections_tolerates_missing_parts():
    text = "gpu\n@@APPS\napps\n@@PS\nps\n@@IPMI\nipmi\n"
    assert split_sections(text) == ("gpu\n", "apps\n", "ps\n", "ipmi\n")

    gpu, apps, ps, ipmi = split_sections("only gpu")
    assert (gpu, apps, ps, ipmi) == ("only gpu", "", "", "")


# ---------------------------------------------------------------------------
# failures, stale state, reconnect, BMC


async def test_three_failures_go_stale_and_loop_continues(tmp_path, rules):
    store = make_store(tmp_path)
    host = make_host()
    cfg = make_config(host, rules=rules)
    src = FakeSource(
        [fake_output("gpu-01")]
        + [OSError("ssh down")] * 3
        + [fake_output("gpu-01")]
    )

    first = await poll_host(host, src, store, cfg, 1_000)
    assert first.ok is True

    for offset, ts in enumerate((1_015, 1_030, 1_045), start=1):
        result = await poll_host(host, src, store, cfg, ts)
        assert result.ok is False
        assert result.path == "none"
        assert "ssh down" in result.error
        expected = "stale" if offset == 3 else "live"
        assert host_state(store, host.name) == expected

    # The last good values are kept, only their timestamp stops advancing.
    rows = latest_by_key(store)
    assert rows["gpu0.core"]["value"] == 64.0
    assert rows["gpu0.core"]["ts"] == 1_000

    # The fourth call succeeds: the source reconnects and the host is live.
    recovered = await poll_host(host, src, store, cfg, 1_060)
    assert recovered.ok is True
    assert host_state(store, host.name) == "live"
    assert latest_by_key(store)["gpu0.core"]["ts"] == 1_060

    polls = store.polls_recent(host.name, 10)
    assert [poll["ts"] for poll in polls] == [1_060, 1_045, 1_030, 1_015, 1_000]
    assert [poll["ok"] for poll in polls] == [True, False, False, False, True]


async def test_run_collector_survives_failures_and_aligned_ticks(tmp_path, rules, caplog):
    class StopLoop(Exception):
        pass

    store = make_store(tmp_path)
    host = make_host()
    cfg = make_config(host, rules=rules)
    src = FakeSource(
        [OSError("ssh down")] * 3 + [fake_output("gpu-01")]
    )
    clock = [0.0]
    states: list[str] = []

    async def on_poll(host_name: str, ts: int) -> None:
        states.append(host_state(store, host_name))
        raise RuntimeError("hook boom")

    async def fake_sleep(delay: float) -> None:
        clock[0] += delay
        if len(states) >= 4:
            raise StopLoop

    with caplog.at_level(logging.ERROR):
        with pytest.raises(StopLoop):
            await run_collector(
                cfg,
                store,
                on_poll,
                source_factory=lambda _host: src,
                clock=lambda: clock[0],
                sleep=fake_sleep,
            )

    # Ticks are aligned to multiples of 15 s and all four polls ran.
    assert states == ["live", "live", "stale", "live"]
    assert [poll["ts"] for poll in reversed(store.polls_recent(host.name, 10))] == [
        15,
        30,
        45,
        60,
    ]
    # A raising hook is logged and never kills the loop.
    assert caplog.text.count("on_poll failed") == 4
    assert host_state(store, host.name) == "live"


async def test_ssh_source_backs_off_and_reconnects():
    host = make_host()
    clock = [100.0]
    calls: list[tuple[float, dict]] = []

    class FakeConn:
        closed = False

        async def run(self, cmd, timeout=None, check=False):
            return SimpleNamespace(exit_status=0, stdout="ok", stderr="")

        def is_closed(self) -> bool:
            return self.closed

        def close(self) -> None:
            self.closed = True

    conn = FakeConn()

    async def connect(hostname, **kwargs):
        calls.append((clock[0], {"hostname": hostname, **kwargs}))
        if len(calls) == 1:
            raise OSError("connection refused")
        return conn

    src = SshSource(host, connect=connect, clock=lambda: clock[0])

    with pytest.raises(OSError):
        await src.run("x")
    assert len(calls) == 1

    # The 5 s backoff gate rejects an immediate retry without connecting.
    with pytest.raises(ConnectionError):
        await src.run("x")
    assert len(calls) == 1

    clock[0] += 6
    assert await src.run("x") == (0, "ok", "")
    assert len(calls) == 2
    first_kwargs = calls[0][1]
    assert first_kwargs["hostname"] == "192.0.2.10"
    assert first_kwargs["username"] == "thermal"
    assert first_kwargs["client_keys"] == ["/secrets/collector_ed25519"]
    assert first_kwargs["known_hosts"] is None

    # The connection is persistent and reused.
    await src.run("x")
    assert len(calls) == 2
    src.close()
    assert conn.closed is True


async def test_bmc_fallback_when_ssh_fails(tmp_path):
    store = make_store(tmp_path)
    host = make_host("gpu-01", bmc=BmcCfg("gpu-01-bmc", "ADMIN", None))
    cfg = make_config(host)
    bmc = FakeSource([(0, fixture_text("gpu-01.ipmi_sensor.txt"), "")])

    result = await poll_host(
        host,
        FakeSource([OSError("ssh down")]),
        store,
        cfg,
        1_000,
        bmc_src=bmc,
    )

    assert result.ok is True
    assert result.path == "bmc"
    assert host_state(store, host.name) == "bmc"
    poll = store.polls_recent(host.name, 1)[0]
    assert poll["path"] == "bmc" and poll["ok"] is True

    # Only fans and temperatures were written; GPU tiles keep their last values.
    keys = set(latest_by_key(store))
    assert "ipmi.CPU_FAN" in keys
    assert not any(key.startswith("gpu") for key in keys)


async def test_bmc_failure_records_none_path(tmp_path):
    store = make_store(tmp_path)
    host = make_host("gpu-01", bmc=BmcCfg("gpu-01-bmc", "ADMIN", None))
    cfg = make_config(host)
    bmc = FakeSource([TimeoutError("bmc timeout")] * 3)

    for ts in (1_000, 1_015, 1_030):
        result = await poll_host(
            host, FakeSource([OSError("ssh down")]), store, cfg, ts, bmc_src=bmc
        )
        assert result.path == "none"
        assert result.ok is False
        assert "ssh down" in result.error and "bmc timeout" in result.error

    assert host_state(store, host.name) == "stale"


async def test_bmc_source_command_and_password_env(monkeypatch):
    captured: dict = {}

    class FakeProc:
        returncode = 0

        async def communicate(self):
            return (b"CPU_FAN | 2400 | RPM | ok\n", b"")

    async def fake_exec(*argv, **kwargs):
        captured["argv"] = argv
        captured["env"] = kwargs["env"]
        return FakeProc()

    monkeypatch.setattr(
        "thermal.sources.asyncio.create_subprocess_exec", fake_exec
    )
    monkeypatch.setenv("GPU_01_IPMI_PASSWORD", "s3cret")

    src = BmcSource(BmcCfg("gpu-01-bmc", "ADMIN", "GPU_01_IPMI_PASSWORD"))
    code, out, err = await src.run(timeout=5)

    assert captured["argv"] == (
        "ipmitool",
        "-I",
        "lanplus",
        "-H",
        "gpu-01-bmc",
        "-U",
        "ADMIN",
        "-E",
        "sensor",
    )
    assert captured["env"]["IPMI_PASSWORD"] == "s3cret"
    assert (code, err) == (0, "")
    assert parse_ipmi(out)[0].value == 2400.0


def test_parsers_agree_with_fixture_counts():
    """Guard the concrete counts the collector test relies on."""
    temps, gpus, _ = parse_nvidia_gpus(
        fixture_text("gpu-01.nvidia_gpu_v2.txt")
    )
    assert len(temps) == 48
    assert len(gpus) == 6
    assert len(parse_ipmi(fixture_text("gpu-01.ipmi_sensor.txt"))) == 34


async def test_ssh_source_backoff_caps_at_120s():
    """Repeated failures back off 5s, 10s, 20s ... and stop doubling at 120s."""
    host = make_host()
    clock = [100.0]
    attempts: list[float] = []

    async def connect(hostname, **kwargs):
        attempts.append(clock[0])
        raise OSError("down")

    src = SshSource(host, connect=connect, clock=lambda: clock[0])

    for _ in range(8):
        while True:
            before = len(attempts)
            try:
                await src.run("x")
            except ConnectionError:
                # The gate is closed; step the clock until it opens.
                clock[0] += 1.0
                continue
            except OSError:
                pass
            assert len(attempts) == before + 1
            break

    gaps = [b - a for a, b in zip(attempts, attempts[1:])]
    assert gaps == [5.0, 10.0, 20.0, 40.0, 80.0, 120.0, 120.0]
